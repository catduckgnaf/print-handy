"""#2230 section 5: the Spools, restock and cost leftovers of the Web UI rebuild.

Every test goes through the real Web UI server. Spoolman is a fake (an
in-process stand-in or a patched list), the print records are temp
files, and nothing reaches a printer.
"""
import csv
import html
import http.client
import io
import json
import re
import threading
import urllib.parse
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

import pytest

from print_handy import settings
from print_handy.core import cost, spoolman_client
from print_handy.core import filament_forecast as ff
from print_handy.webui import cost_page
from print_handy.webui import server

SPOOLMAN_URL = "http://spoolman.test:7912"


def _call(port, method, path, body=None, headers=None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=20)
    try:
        conn.request(method, path, body=body, headers=headers or {})
        response = conn.getresponse()
        return response.status, response, response.read().decode("utf-8", "replace")
    finally:
        conn.close()


@contextmanager
def _running(data, environ=None):
    httpd = server.make_server(data, environ=environ or {}, port=0, snapshot_func=lambda: {})
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        yield httpd.server_address[1]
    finally:
        httpd.shutdown()
        httpd.server_close()


# ---------------------------------------------------------------- Spools page

@pytest.fixture
def spools_page(tmp_path):
    """GET /spools/<printer> with the seeded spools (865.722 g, 12.3456 g, 999.999 g)."""
    from tests.fixtures.webui_seeded import SeededWebUI

    with SeededWebUI(root=tmp_path / "seed") as seed:
        local = tmp_path / "local.yaml"
        local.write_text(f"paths:\n  state_home: {tmp_path}/hermes\n"
                         "webui:\n  enabled: true\n  port: 8765\n  controls_enabled: true\n",
                         encoding="utf-8")
        environ = {"PRINT_HANDY_CONFIG": str(local)}
        data = settings.load(local=local, environ=environ)
        seed.configure(data)
        printer = settings.default_printer_id(data)
        with _running(data, environ) as port:
            status, _, page = _call(port, "GET", f"/spools/{printer}")
    assert status == 200
    return page.split('<div class="spools-page">', 1)[1]


_ADVANCED = "<summary>Advanced edit</summary>"


def _advanced_edit(page):
    return page.split(_ADVANCED, 1)[1].split("</details>", 1)[0]


def _outside_advanced_edit(page):
    before, rest = page.split(_ADVANCED, 1)
    return before + rest.split("</details>", 1)[1]


def _slot_cards(page):
    loaded = page.split("<h2>Loaded</h2>", 1)[1].split("<h2>", 1)[0]
    return [part.split("</article>", 1)[0] for part in loaded.split("<article")[1:]]


def test_1766_grams_are_whole_everywhere_but_the_advanced_edit(spools_page):
    outside = _outside_advanced_edit(spools_page)
    for exact in ("865.722", "12.3456", "999.999", "412.0384"):
        assert exact not in outside
    # No weight with a decimal point is left anywhere outside the Advanced edit.
    assert re.findall(r"\d+\.\d+\s*g\b", html.unescape(outside)) == []
    slot_one = next(card for card in _slot_cards(spools_page) if 'id="slot-1"' in card)
    assert "866 g left" in slot_one
    assert 'name="remaining_weight" type="number" step="any" min="0" required value="866"' in slot_one
    # The shelf card of the 12.3456 g spool starts its box on 12, not on the decimals.
    shelf = spools_page.split("<h2>Spools</h2>", 1)[1].split("<h2>", 1)[0]
    card = next(part for part in shelf.split("<article")[1:] if "#22 ·" in part)
    assert "12 g left" in card and 'required value="12"' in card


@pytest.mark.parametrize("stored,shown", [
    (1234.56789, " (exactly 1234.56789 g)"),      # more than six significant digits
    (0.000123456789, " (exactly 0.000123456789 g)"),
    (865.722, " (exactly 865.722 g)"),
    (866, ""), (866.0, ""), (None, ""), (True, ""), (float("nan"), ""),
])
def test_1766_the_exact_weight_label_reads_back_as_the_stored_number(stored, shown):
    from print_handy.webui import spools
    label = spools._exact_grams({"remaining_weight": stored})
    assert label == shown
    if shown:
        assert float(label.split()[1]) == stored


def test_1766_the_advanced_edit_shows_and_takes_the_exact_weight(spools_page):
    advanced = html.unescape(_advanced_edit(spools_page))
    assert "866 g left (exactly 865.722 g)" in advanced
    assert "(exactly 12.3456 g)" in advanced
    assert "(exactly 999.999 g)" in advanced
    # A whole-gram spool gets no second figure.
    assert re.search(r"#30 · 520 g left</option>", advanced)
    assert ('Exact remaining weight (g) <input name="remaining_weight" type="number" '
            'step="any" min="0">') in advanced
    # The Advanced edit is folded away until it is opened.
    fold = spools_page.split(_ADVANCED, 1)[0].rsplit("<details", 1)[1]
    assert " open" not in fold


def test_1766_a_slot_card_shows_at_most_two_actions_and_keeps_the_rest_folded(spools_page):
    cards = _slot_cards(spools_page)
    assert len(cards) == 4
    for card in cards:
        visible = re.sub(r"<details.*?</details>", "", card, flags=re.S)
        buttons = re.findall(r"<button[^>]*>([^<]*)</button>", visible)
        assert len(buttons) <= 2, buttons
        assert set(buttons) <= {"Set", "Load"}
        folded = "".join(re.findall(r"<details.*?</details>", card, flags=re.S))
        assert re.findall(r"<button[^>]*>([^<]*)</button>", folded) == [
            "Rename", "Put back on shelf", "Archive"]
        assert "<details" in card and "<details open" not in card


# ------------------------------------------------------------- restock (Data)

def _record(n, material, color):
    started = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat()
    return {"print_number": n, "title": f"Part {n}", "status": "completed",
            "printer": "Garage AD5X", "started_at": started, "print_duration_seconds": 3600,
            "filament_used_g": 900.0, "filament_material": material,
            "filament_color": color}


def _spool(spool_id, material, color, *, price=None, filament_price=None, comment="",
           extra=None, filament_extra=None):
    filament = {"material": material, "name": color, "price": filament_price, "weight": 1000}
    filament.update(filament_extra or {})
    return {"id": spool_id, "remaining_weight": 100, "archived": False, "location": "shelf",
            "comment": comment, "extra": extra or {}, "price": price, "initial_weight": 1000,
            "filament": filament}


SPOOLS = [
    # Priced on the spool, with the documented purchase note.
    _spool(1, "PLA", "Black", price=20,
           comment="created by Print Handy; purchased: https://shop.example/pla-black"),
    # Priced only on the filament profile. Every other place a URL could hide.
    _spool(2, "PETG", "Orange", filament_price=30,
           comment="reorder at https://other.example/petg",
           extra={"url": json.dumps("https://other.example/extra")},
           filament_extra={"article_number": "https://other.example/article",
                           "external_id": "https://other.example/external",
                           "extra": {"shop": json.dumps("https://other.example/filament")}}),
    # No price anywhere in Spoolman.
    _spool(3, "ASA", "Teal"),
]


@pytest.fixture
def restock(tmp_path, monkeypatch):
    """(restock block of /api/data, GET /data, GET /data/restock.csv) for SPOOLS."""
    prints = tmp_path / "vault" / "Prints"
    prints.mkdir(parents=True)
    for record in (_record(1, "PLA", "Black"), _record(2, "PETG", "Orange"),
                   _record(3, "ASA", "Teal")):
        (prints / f"{record['print_number']}.json").write_text(json.dumps(record))
    local = tmp_path / "local.yaml"
    local.write_text(f"paths:\n  state_home: {tmp_path}/hermes\n"
                     f"  records_vault: {tmp_path}/vault\n"
                     f"services:\n  spoolman_url: {SPOOLMAN_URL}\n"
                     "webui:\n  enabled: true\n  port: 8765\n")
    data = settings.load(local=local, environ={})
    monkeypatch.setattr(spoolman_client, "list_spools", lambda **_kwargs: SPOOLS)
    with _running(data) as port:
        status, _, body = _call(port, "GET", "/api/data")
        assert status == 200
        _, _, page = _call(port, "GET", "/data")
        _, _, table = _call(port, "GET", "/data/restock.csv")
    return json.loads(body)["filament_forecast"]["restock"], page, table


def _restock_section(page):
    return page.split("<h2>Restock</h2>", 1)[1].split("</section>", 1)[0]


def _card(page, name):
    return _restock_section(page).split(f"<h3>{name}</h3>", 1)[1].split("</article>", 1)[0]


def test_1757_every_price_names_its_cost_engine_source_and_an_unpriced_row_is_left_out(restock):
    payload, page, _table = restock
    rows = {f"{row['material']} {row['color']}": row for row in payload["rows"]}
    assert set(rows) == {"PLA Black", "PETG Orange", "ASA Teal"}
    # The cost engine's precedence: the spool's own price, then the filament profile.
    assert rows["PLA Black"]["price_source"] == "spool price (Spoolman spool 1)"
    assert rows["PLA Black"]["price_per_kg"] == 20.0
    assert rows["PETG Orange"]["price_source"] == "filament profile price (Spoolman)"
    assert rows["PETG Orange"]["price_per_kg"] == 30.0
    # No Spoolman price: unknown, never the workspace default and never zero.
    assert rows["ASA Teal"]["price_per_kg"] is None
    assert rows["ASA Teal"]["price_source"] == "price unknown"
    assert rows["ASA Teal"]["line_total"] is None
    # 900 g in the last 30 days, 100 g on hand: 800 g to buy of each.
    assert rows["PLA Black"]["line_total"] == 16.0
    assert rows["PETG Orange"]["line_total"] == 24.0
    assert payload["total"] == 40.0
    assert payload["total_label"] == "partial"
    assert "20.0 per kg (spool price (Spoolman spool 1)). about 16.00 for this quantity." \
        in _card(page, "PLA Black")
    assert "30.0 per kg (filament profile price (Spoolman)). about 24.00 for this quantity." \
        in _card(page, "PETG Orange")
    unpriced = _card(page, "ASA Teal")
    assert "price unknown, so it is left out of the total." in unpriced
    assert "per kg" not in unpriced and "0.00" not in unpriced
    assert "Total 40.00 (partial). " in _restock_section(page)


def test_1757_a_purchase_link_comes_only_from_the_purchased_note_on_the_spool(restock):
    payload, page, table = restock
    rows = {f"{row['material']} {row['color']}": row for row in payload["rows"]}
    assert rows["PLA Black"]["purchase_url"] == "https://shop.example/pla-black"
    assert '<a href="https://shop.example/pla-black">Purchase link</a>' in _card(page, "PLA Black")
    # A URL in a comment without the note, an extra field, the article number or
    # the external id is not a purchase link.
    assert rows["PETG Orange"]["purchase_url"] == ""
    assert rows["ASA Teal"]["purchase_url"] == ""
    assert "Purchase link" not in _card(page, "PETG Orange")
    assert "Purchase link" not in _card(page, "ASA Teal")
    assert "other.example" not in page
    assert "other.example" not in table
    assert _restock_section(page).count("Purchase link") == 1


def test_1757_the_copy_text_and_the_csv_carry_what_the_cards_show(restock):
    payload, page, table = restock
    section = _restock_section(page)
    # Copy: the text box holds the plain-text list built from the same payload.
    copied = html.unescape(re.search(r"<textarea[^>]*readonly[^>]*>(.*?)</textarea>",
                                     section, flags=re.S).group(1))
    assert copied == ff.copy_text(payload)
    lines = copied.splitlines()
    assert len(lines) == len(payload["rows"]) + 1
    for row, line in zip(payload["rows"], lines[:-1], strict=True):
        words = ff.row_words(row)
        card = html.unescape(_card(page, words["name"]))
        assert line.startswith(f"{words['name']}: ")
        for part in (words["quantity"], words["reason"], words["price"], words["cost"],
                     words["flags"], words["link"]):
            assert part in card
            assert part in line
    assert lines[-1] == "Total 40.00 (partial)"
    assert lines[-1] in section
    # CSV: the same rows, in the same order, with the same values.
    cells = list(csv.reader(io.StringIO(table)))
    assert [row[:2] for row in cells[1:-1]] == [[row["material"], row["color"]]
                                                for row in payload["rows"]]
    for row, line in zip(payload["rows"], cells[1:-1], strict=True):
        card = html.unescape(_card(page, f"{row['material']} {row['color']}"))
        suggest, price, source, line_total, link = line[3], line[4], line[5], line[6], line[7]
        assert suggest == str(row["suggest_g"]) and f"{suggest} g." in card
        assert link == row["purchase_url"]
        if row["price_per_kg"] is None:
            assert (price, source, line_total) == ("", "price unknown", "")
            assert "price unknown" in card
        else:
            assert f"{price} per kg ({source})" in card
            assert f"about {float(line_total):.2f} for this quantity" in card
    assert cells[-1][0] == "total" and cells[-1][1] == "partial"
    assert float(cells[-1][6]) == payload["total"] == 40.0


# ------------------------------------------------------------------ Print cost

def test_1769_post_cost_answers_a_result_card_with_the_breakdown_and_the_price_source(tmp_path):
    local = tmp_path / "local.yaml"
    local.write_text(f"paths:\n  state_home: {tmp_path}/hermes\n"
                     "webui:\n  enabled: true\n  port: 8765\n")
    data = settings.load(local=local, environ={})
    form = {"technology": "fdm", "amount": "50", "hours": "3", "parts": "1",
            "price_per_kg": "20"}
    with _running(data) as port:
        status, response, page = _call(port, "GET", "/cost")
        assert status == 200
        # Before calculating there is no result and no cost figure on the screen.
        assert 'id="cost-result"' not in page
        token = re.search(r'name="_csrf" value="([^"]+)"', page).group(1)
        cookie = (response.getheader("Set-Cookie") or "").split(";", 1)[0]
        status, _, priced = _call(
            port, "POST", "/cost", body=urllib.parse.urlencode({"_csrf": token, **form}),
            headers={"Content-Type": "application/x-www-form-urlencoded", "Cookie": cookie})
    assert status == 200
    job, profile, workspace = cost_page.job_from_form(
        {key: [value] for key, value in form.items()}, data)
    result = cost.compute(job, profile, workspace)
    card = html.unescape(priced.split('id="cost-result"', 1)[1].split("</section>", 1)[0])
    assert result.lines
    for entry in result.lines:
        assert entry["label"] in card
        assert f"{result.currency_code} {entry['amount']:.2f}" in card
    assert f"{result.currency_code} {result.cost_per_build:.2f}" in card
    sources = result.provenance["price_sources"]
    assert sources == ["manual price"]
    assert "Price source: manual price." in card
