"""Restock routes on the Data page (#1757): the expected date a Mark
ordered post saves, and the CSV export the page links to.

Everything runs through the real Web UI server. Spoolman is a fake
list and the print records are temp files; nothing reaches a printer.
"""
import csv
import html
import http.client
import io
import json
import re
import threading
import urllib.parse
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

from print_handy import settings
from print_handy.core import spoolman_client
from print_handy.webui import data as data_module
from print_handy.webui import server

SPOOLMAN_URL = "http://spoolman.test:7912"


def _record(n, printer, material, color):
    started = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat()
    return {"print_number": n, "title": f"Part {n}", "status": "completed",
            "printer": printer, "started_at": started, "print_duration_seconds": 3600,
            "filament_used_g": 900.0, "filament_material": material,
            "filament_color": color}


def _spool(spool_id, material, color):
    return {"id": spool_id, "remaining_weight": 100, "archived": False, "location": "shelf",
            "comment": "", "extra": {}, "price": 20, "initial_weight": 1000,
            "filament": {"material": material, "name": color, "price": None,
                         "weight": 1000}}


@pytest.fixture
def served(tmp_path, monkeypatch):
    prints = tmp_path / "vault" / "Prints"
    prints.mkdir(parents=True)
    for record in (_record(1, "Garage AD5X", "PLA", "Black"),
                   _record(2, "Voron 2.4", "PETG", "Orange")):
        (prints / f"{record['print_number']}.json").write_text(json.dumps(record))
    local = Path(tmp_path) / "local.yaml"
    local.write_text(f"paths:\n  state_home: {tmp_path}/hermes\n"
                     f"  records_vault: {tmp_path}/vault\n"
                     f"services:\n  spoolman_url: {SPOOLMAN_URL}\n"
                     "webui:\n  enabled: true\n  port: 8765\n")
    data = settings.load(local=local, environ={})
    spools = [_spool(1, "PLA", "Black"), _spool(2, "PETG", "Orange")]
    monkeypatch.setattr(spoolman_client, "list_spools", lambda **_kwargs: spools)
    httpd = server.make_server(data, environ={}, port=0, snapshot_func=lambda: {})
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield httpd, data
    httpd.shutdown()
    httpd.server_close()


def _call(httpd, method, path, body=None, headers=None):
    conn = http.client.HTTPConnection("127.0.0.1", httpd.server_address[1], timeout=20)
    try:
        conn.request(method, path, body=body, headers=headers or {})
        response = conn.getresponse()
        return response.status, response, response.read().decode("utf-8", "replace")
    finally:
        conn.close()


def _restock_section(page):
    return page.split("<h2>Restock</h2>", 1)[1].split("</section>", 1)[0]


def _card(page, material, color):
    section = _restock_section(page)
    heading = f"<h3>{material} {color}</h3>"
    assert heading in section
    return section.split(heading, 1)[1].split("</article>", 1)[0]


def _post_order(httpd, expected, action="ordered"):
    status, response, page = _call(httpd, "GET", "/data")
    assert status == 200
    token = re.search(r'name="_csrf" value="([^"]+)"', page).group(1)
    cookie = (response.getheader("Set-Cookie") or "").split(";", 1)[0]
    body = urllib.parse.urlencode({"_csrf": token, "material": "PLA", "color": "Black",
                                   "action": action, "expected": expected})
    status, response, _ = _call(httpd, "POST", "/data/restock", body=body, headers={
        "Content-Type": "application/x-www-form-urlencoded", "Cookie": cookie})
    return status, response.getheader("Location")


def _orders(data):
    return {row["material"]: row for row in data_module.load_restock_orders(data)}


# ------------------------------------------------------------ expected date

def test_mark_ordered_saves_the_expected_date_and_the_page_shows_it(served):
    httpd, data = served
    expected = (date.today() + timedelta(days=30)).isoformat()
    status, location = _post_order(httpd, expected)
    assert status == 303
    assert location == "/data#data-running-low"
    assert _orders(data)["PLA"]["expected"] == expected
    _, _, page = _call(httpd, "GET", "/data")
    card = _card(page, "PLA", "Black")
    assert f"ordered, expected {expected}" in card
    assert f'name="expected" value="{expected}"' in card


def test_a_past_expected_date_ends_the_hold_instead_of_fourteen_days(served):
    httpd, _data = served
    status, _ = _post_order(httpd, (date.today() - timedelta(days=3)).isoformat())
    assert status == 303
    _, _, page = _call(httpd, "GET", "/data")
    flags = re.search(r'<p class="muted">([^<]*)</p>', _card(page, "PLA", "Black")).group(1)
    assert flags == "running low"


def test_a_blank_date_on_a_new_order_drops_the_old_one(served):
    httpd, data = served
    _post_order(httpd, (date.today() + timedelta(days=30)).isoformat())
    status, _ = _post_order(httpd, "")
    assert status == 303
    order = _orders(data)["PLA"]
    assert "expected" not in order
    assert order["ordered_at"]


def test_an_invalid_expected_date_saves_nothing(served):
    httpd, data = served
    status, location = _post_order(httpd, "next tuesday")
    assert status == 303
    assert location == "/data"
    assert _orders(data) == {}


def test_clear_and_pin_keep_the_saved_date(served):
    httpd, data = served
    expected = (date.today() + timedelta(days=30)).isoformat()
    _post_order(httpd, expected)
    _post_order(httpd, "", action="pin")
    _post_order(httpd, "", action="clear")
    order = _orders(data)["PLA"]
    assert order["expected"] == expected
    assert order["cleared"] is True
    _, _, page = _call(httpd, "GET", "/data")
    flags = re.search(r'<p class="muted">([^<]*)</p>', _card(page, "PLA", "Black")).group(1)
    assert flags == "running low"


# ------------------------------------------------------------------ CSV

def _csv_rows(text):
    return list(csv.reader(io.StringIO(text)))


def test_restock_csv_route_answers_a_csv_with_the_header_row(served):
    httpd, _data = served
    status, response, text = _call(httpd, "GET", "/data/restock.csv")
    assert status == 200
    assert response.getheader("Content-Type") == "text/csv; charset=utf-8"
    assert 'filename="restock.csv"' in response.getheader("Content-Disposition")
    rows = _csv_rows(text)
    assert rows[0] == ["material", "color", "on_hand_g", "suggest_g", "price_per_kg",
                       "price_source", "line_total", "purchase_url", "ordered", "pinned"]
    assert {row[0] for row in rows[1:-1]} == {"PLA", "PETG"}
    assert rows[-1][0] == "total"


def test_restock_csv_route_honors_the_printer_filter(served):
    httpd, _data = served
    _, _, everyone = _call(httpd, "GET", "/data/restock.csv")
    _, _, voron = _call(httpd, "GET", "/data/restock.csv?printer=Voron+2.4")
    suggested = {row[0]: row[3] for row in _csv_rows(everyone)[1:-1]}
    filtered = {row[0]: row[3] for row in _csv_rows(voron)[1:-1]}
    assert suggested["PETG"] == filtered["PETG"]
    assert suggested["PLA"] != filtered["PLA"]  # PLA was printed only on the AD5X


def test_restock_csv_holds_no_secrets(served):
    httpd, _data = served
    _, _, text = _call(httpd, "GET", "/data/restock.csv")
    assert SPOOLMAN_URL not in text
    assert "spoolman.test" not in text
    assert httpd.session_store.form_token not in text
    assert "_csrf" not in text


def test_the_page_csv_link_keeps_the_filter_and_matches_the_cards(served):
    httpd, _data = served
    _, _, page = _call(httpd, "GET", "/data?printer=Voron+2.4")
    href = html.unescape(re.search(r'<a href="([^"]+)">Download CSV</a>', page).group(1))
    assert urllib.parse.parse_qs(urllib.parse.urlsplit(href).query) == {
        "printer": ["Voron 2.4"]}
    status, _, text = _call(httpd, "GET", href)
    assert status == 200
    for row in _csv_rows(text)[1:-1]:
        material, color, suggest = row[0], row[1], row[3]
        assert f"<p>{suggest} g." in _card(page, material, color)
