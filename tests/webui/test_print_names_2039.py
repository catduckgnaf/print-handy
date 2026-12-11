"""Readable print names on the Web UI (#2039), through the real routes.

The Status page (overall card and dashboard), the Printers page and the
Data tab show the resolver's label, keep the printer's own file name on
hover, escape a hostile title, and never show a folder or a hash as text.
The live status API still serves the exact file name: the label is
display only.
"""
import http.client
import json
import re
import tempfile
import threading
from pathlib import Path
from unittest import mock

from print_handy import settings
from print_handy.webui import server

SHA = "5869735638d19cbd24e19e141476903f94d919f2b4f401dfe5e3b72af8b18965"
LIVE_FILE = f"Bag-Clip_plate_1_{SHA}.gcode"
SNAP = {
    "version": "0.test", "host": "testhost", "ok": True,
    "printer": {"model": "flashforge.ad5x", "name": "Flashforge AD5X",
                "vendor": "flashforge", "connection": "moonraker"},
    "bot": {"platform": "discord", "mode": "standalone", "ok": True,
            "reason": "connected", "heartbeat": {"connected": True}},
    "listener": {"required": True, "ok": True, "reason": "alive"},
    "spoolman": {"bundled": True, "url": "http://127.0.0.1:8000", "ok": True,
                 "detail": "HTTP 200"},
    "services": {}, "doctor": [], "components": {"ready": True},
}
PRINTING = {"state": "printing", "filename": LIVE_FILE, "progress": 0.42,
            "hotend_c": 210.4, "bed_c": 60.2, "hotend_target_c": 210,
            "bed_target_c": 60, "layer": 30, "total_layers": 100, "remaining_min": 25}
RECORDS = [
    {"print_number": 4, "status": "completed", "title": None,
     "job_key": f"/srv/archive/job-9/Secret-Hinge_plate_2_{SHA}.gcode",
     "started_at": "2026-11-12T10:00:00Z", "completed_at": "2026-11-12T11:00:00Z"},
    {"print_number": 5, "status": "completed", "title": "<script>alert(1)</script>",
     "gcode_file": "hostile.gcode",
     "started_at": "2026-11-13T10:00:00Z", "completed_at": "2026-11-13T11:00:00Z"},
    {"print_number": 6, "status": "failed", "title": None, "job_key": f"{SHA}.gcode",
     "started_at": "2026-11-14T10:00:00Z", "completed_at": "2026-11-14T10:20:00Z"},
]


def status_for(printer_id):
    return 200, {"ok": True, "id": printer_id, "name": "Garage AD5X",
                 "model": "flashforge.ad5x", "status": dict(PRINTING)}


def spools_for(printer_id):
    return 200, {"ok": True, "id": printer_id, "slots": [], "shelf": [], "spools": [],
                 "conflicts": []}


def visible_text(page):
    """The page without its tags, attributes or scripts: what a person reads."""
    page = re.sub(r"<(script|style)\b.*?</\1>", "", page, flags=re.S)
    return re.sub(r"<[^>]*>", " ", page)


def serve(tmp, records=None):
    local = Path(tmp) / "local.yaml"
    local.write_text(f"paths:\n  state_home: {tmp}/hermes\n  records_vault: {tmp}/vault\n"
                     "webui:\n  enabled: true\n  port: 8765\n"
                     "timelapse:\n  wrapped_enabled: true\n")
    prints = Path(tmp) / "vault" / "Prints"
    prints.mkdir(parents=True)
    for record in (RECORDS if records is None else records):
        (prints / f"print-{record['print_number']}.json").write_text(json.dumps(record))
    data = settings.load(local=local, environ={})
    httpd = server.make_server(data, environ={}, port=0, snapshot_func=lambda: SNAP,
                               printer_status_func=status_for, spools_view_func=spools_for)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd


def get(httpd, path, headers=None):
    conn = http.client.HTTPConnection("127.0.0.1", httpd.server_address[1], timeout=10)
    try:
        conn.request("GET", path, headers=headers or {})
        response = conn.getresponse()
        return response.status, response.read().decode("utf-8")
    finally:
        conn.close()


def test_web_ui_pages_show_readable_names_and_keep_the_file_on_hover():
    with tempfile.TemporaryDirectory() as tmp:
        httpd = serve(tmp)
        try:
            overall = (200, {"ok": True, "id": "flashforge-ad5x", "status": dict(PRINTING)})
            with mock.patch.object(server.status_module, "printer_status", return_value=overall):
                status_code, status_page = get(httpd, "/")
            printers_code, printers_page = get(httpd, "/printers")
            data_code, data_page = get(httpd, "/data", {"Accept": "text/html"})
            api_code, api_body = get(httpd, "/api/printers/flashforge-ad5x/status")
        finally:
            httpd.shutdown()
            httpd.server_close()
    assert (status_code, printers_code, data_code, api_code) == (200, 200, 200, 200)
    hover = f'title="{LIVE_FILE}"'
    # Status page: the overall card's job line and the dashboard card.
    assert f'<p class="job-line" {hover}>Bag-Clip · Plate 1</p>' in status_page
    assert f'<p class="muted" {hover}>Bag-Clip · Plate 1</p>' in status_page
    # Printers page: the live job line.
    assert f'<p class="muted" {hover}>Current job: Bag-Clip · Plate 1</p>' in printers_page
    # History on the Status page and the Data tab: resolved names, a neutral
    # label for a hash-only file, the hostile title escaped.
    for page in (status_page, data_page):
        text = visible_text(page)
        assert "Secret-Hinge · Plate 2" in text and "Print #6" in text
        assert "&lt;script&gt;alert(1)&lt;/script&gt;" in page
        assert "<script>alert(1)" not in page
        assert SHA not in text and "/srv/archive" not in page
    assert f'title="Secret-Hinge_plate_2_{SHA}.gcode">Secret-Hinge · Plate 2</span>' in data_page
    for page in (status_page, printers_page):
        assert SHA not in visible_text(page)
    # The live status API still carries the exact printer file name.
    assert json.loads(api_body)["status"]["filename"] == LIVE_FILE


def test_printers_page_resolves_an_idle_printers_last_job():
    from print_handy.webui import printers_page

    roster = [{"id": "workshop-ad5x", "name": "Workshop", "model": "flashforge.ad5x"}]
    for last_job in (LIVE_FILE, f"/srv/gcodes/job-3/{LIVE_FILE}"):
        page = printers_page.render(
            roster, form_token="t",
            live_by_id={"workshop-ad5x": {"state": "idle", "last_job": last_job}})
        assert f'<p class="muted" title="{LIVE_FILE}">Last job: Bag-Clip · Plate 1</p>' in page
        assert SHA not in visible_text(page) and "/srv/gcodes" not in page
    # A record title with a slash is a title, not a path: it stays whole.
    page = printers_page.render(
        roster, form_token="t",
        live_by_id={"workshop-ad5x": {"state": "idle", "last_job": "A/B bracket <v2>"}})
    assert "Last job: A/B bracket &lt;v2&gt;</p>" in page


def test_cost_page_dashboard_insults_and_pasta_reel_hide_private_paths():
    """#2039 criterion 3: private paths inside record['title'] and gcode_file never
    reach /cost, dashboard insults, or pasta reel cards, and HTML is escaped."""
    from print_handy.webui import dashboard, pasta_reel

    cost_records = [
        {"print_number": 10, "status": "completed",
         "title": "/srv/private/vault/Secret-Bracket_v2.3mf",
         "gcode_file": "/srv/private/vault/Secret-Bracket_v2.gcode",
         "started_at": "2026-11-15T10:00:00Z", "completed_at": "2026-11-15T11:00:00Z",
         "filament_material": "PLA", "filament_used_g": 20.0, "print_duration_seconds": 3600,
         "cost": {"cost_per_build": 2.4, "out_of_pocket": 1.1, "currency_code": "USD"}},
        {"print_number": 11, "status": "failed",
         "title": "C:\\prints\\secret\\Hidden-Mount.stl",
         "gcode_file": "Hidden-Mount.gcode",
         "started_at": "2026-11-16T10:00:00Z", "completed_at": "2026-11-16T10:30:00Z",
         "filament_material": "PETG", "filament_used_g": 15.0, "print_duration_seconds": 1800,
         "cost": {"cost_per_build": 1.8, "out_of_pocket": 0.9, "currency_code": "USD"}},
        {"print_number": 12, "status": "completed", "title": None,
         "gcode_file": f"/srv/archive/job-11/Bag-Clip_plate_1_{SHA}.gcode",
         "started_at": "2026-11-17T10:00:00Z", "completed_at": "2026-11-17T11:00:00Z",
         "filament_material": "PLA", "filament_used_g": 12.0, "print_duration_seconds": 2400,
         "cost": {"cost_per_build": 1.5, "out_of_pocket": 0.7, "currency_code": "USD"}},
        {"print_number": 13, "status": "completed",
         "title": "<img src=x onerror=alert(1)>",
         "gcode_file": "hostile.gcode",
         "started_at": "2026-11-18T10:00:00Z", "completed_at": "2026-11-18T11:00:00Z",
         "cost": {"cost_per_build": 1.0, "out_of_pocket": 0.5, "currency_code": "USD"}},
    ]
    with tempfile.TemporaryDirectory() as tmp:
        httpd = serve(tmp, records=cost_records)
        try:
            overall = (200, {"ok": True, "id": "flashforge-ad5x", "status": dict(PRINTING)})
            with mock.patch.object(server.status_module, "printer_status", return_value=overall):
                status_code, status_page = get(httpd, "/")
            cost_code, cost_page = get(httpd, "/cost")
            insults = dashboard.latest_insults({"paths": {"records_vault": f"{tmp}/vault"}}, limit=10)
        finally:
            httpd.shutdown()
            httpd.server_close()

    assert (status_code, cost_code) == (200, 200)
    for page in (status_page, cost_page):
        text = visible_text(page)
        assert "Secret-Bracket v2" in text
        assert "Hidden-Mount" in text
        assert "Bag-Clip · Plate 1" in text
        assert "&lt;img src=x onerror=alert(1)&gt;" in page
        assert "<img src=x onerror=alert(1)>" not in page
        assert SHA not in text
        for secret in ("/srv/private", "C:\\prints\\secret", "/srv/archive"):
            assert secret not in page
            assert secret not in text
    assert f'title="Bag-Clip_plate_1_{SHA}.gcode">Bag-Clip · Plate 1</span>' in cost_page

    insult_titles = [row["title"] for row in insults]
    assert "Secret-Bracket v2" in insult_titles
    assert "Hidden-Mount" in insult_titles
    assert "Bag-Clip · Plate 1" in insult_titles
    for row in insults:
        for secret in ("/srv/private", "C:\\prints\\secret", "/srv/archive", SHA):
            assert secret not in row["title"]
            assert secret not in row["line"]

    for rec in cost_records[:3]:
        entry = {"print_number": rec["print_number"], "kind": "pasta", "record": rec}
        card = pasta_reel.label_card(entry, 2026)
        roast_line = pasta_reel.roast_line(entry, 2026)
        for secret in ("/srv/private", "C:\\prints\\secret", "/srv/archive", SHA):
            assert secret not in card["hero"]
            assert secret not in roast_line
