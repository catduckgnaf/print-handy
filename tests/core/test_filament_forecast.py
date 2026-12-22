"""Clock-injected forecast and restock (#1756, #1757)."""
from datetime import datetime, timedelta, timezone

from print_handy.core import filament_forecast as ff
from print_handy.core.cost import WorkspaceCost

NOW = datetime(2026, 6, 15, 12, 0, tzinfo=timezone.utc)


def _record(days_ago, grams, status="completed", material="PLA", color="Black"):
    started = (NOW - timedelta(days=days_ago)).isoformat()
    return {"status": status, "started_at": started, "filament_used_g": grams,
            "filament_material": material, "filament_color": color}


def _spool(grams, *, material="PLA", color="Black", location="shelf", price=20, weight=1000,
           archived=False, comment="", extra=None):
    spool = {
        "id": 1, "remaining_weight": grams, "archived": archived, "location": location,
        "comment": comment, "extra": extra or {}, "price": price,
        "initial_weight": weight,
        "filament": {"material": material, "name": color, "price": None, "weight": weight},
    }
    return spool


def test_no_history_does_not_invent_a_runout():
    rows = ff.forecast([], [_spool(400)], now=NOW)
    assert rows[0]["days_left"] is None
    assert rows[0]["low"] is False
    assert "no completed or failed" in rows[0]["reason"]
    stock = ff.restock(rows, now=NOW, workspace=WorkspaceCost())
    assert stock["rows"][0]["suggest_g"] == 0
    assert "no history" in stock["rows"][0]["suggest_reason"]


def test_one_spool_uses_thirty_day_pace_and_failed_prints():
    records = [_record(2, 300, "completed"), _record(10, 300, "failed"),
               _record(3, 900, "canceled")]
    rows = ff.forecast(records, [_spool(600)], now=NOW, low_days=14)
    assert rows[0]["used_30_g"] == 600
    assert rows[0]["on_hand_g"] == 600
    assert rows[0]["days_left"] == 30.0  # 600g / (600g/30d)
    assert rows[0]["low"] is False


def test_several_spools_of_one_material_sum_and_sealed_counts():
    spools = [_spool(200), _spool(800, location="sealed backup"), _spool(50)]
    records = [_record(1, 900)]
    rows = ff.forecast(records, spools, now=NOW)
    assert len(rows) == 1
    assert rows[0]["on_hand_g"] == 1050
    assert rows[0]["sealed_g"] == 800
    covered = ff.restock(rows, now=NOW, days_on_hand=30, workspace=WorkspaceCost())
    assert covered["rows"] == []  # sealed backups cover the 30-day target
    open_only = ff.forecast(records, [_spool(200), _spool(50)], now=NOW)
    short = ff.restock(open_only, now=NOW, days_on_hand=30, workspace=WorkspaceCost())
    assert short["rows"][0]["suggest_g"] == 650


def test_unknown_weight_is_not_zero():
    spool = _spool(None)
    spool["remaining_weight"] = None
    spool["price"] = None
    rows = ff.forecast([_record(1, 100)], [spool], now=NOW)
    assert rows[0]["on_hand_g"] is None
    assert rows[0]["unknown_spools"] == 1
    assert rows[0]["reason"] == "weight unknown"
    stock = ff.restock(rows, now=NOW, workspace=WorkspaceCost())
    assert stock["rows"][0]["suggest_g"] is None
    assert stock["rows"][0]["price_source"] == "price unknown"
    assert stock["total"] is None
    assert stock["total_label"] == "partial"


def test_price_comes_from_the_spool_and_the_link_from_the_comment():
    spool = _spool(100, price=25, comment="created by Print Handy; purchased: https://shop.example/pla")
    rows = ff.forecast([_record(1, 900)], [spool], now=NOW, low_days=30)
    stock = ff.restock(rows, now=NOW, days_on_hand=30, workspace=WorkspaceCost())
    row = stock["rows"][0]
    assert row["price_source"].startswith("spool price")
    assert row["price_per_kg"] == 25.0
    assert row["purchase_url"] == "https://shop.example/pla"
    assert "https://shop.example/pla" in ff.copy_text(stock)
    assert "https://shop.example/pla" in ff.csv_text(stock)
    assert "price unknown" not in ff.csv_text(stock).splitlines()[1]


def test_workspace_default_is_not_a_restock_price():
    spool = _spool(100, price=None)
    spool["price"] = None
    spool["filament"]["price"] = None
    rows = ff.forecast([_record(1, 900)], [spool], now=NOW)
    stock = ff.restock(rows, now=NOW, workspace=WorkspaceCost())
    assert stock["rows"][0]["price_source"] == "price unknown"
    assert stock["total_label"] == "partial"


def test_ordered_row_suppresses_the_flag_until_expected_or_fourteen_days():
    records = [_record(1, 900)]
    rows = ff.forecast(records, [_spool(10)], now=NOW, low_days=14)
    assert rows[0]["low"] is True
    held = ff.restock(rows, now=NOW, workspace=WorkspaceCost(), orders=[{
        "material": "PLA", "color": "Black",
        "ordered_at": (NOW - timedelta(days=1)).isoformat(),
        "expected": (NOW + timedelta(days=5)).isoformat(),
    }])
    assert held["rows"][0]["ordered"] is True and held["rows"][0]["low"] is False
    expired = ff.restock(rows, now=NOW, workspace=WorkspaceCost(), orders=[{
        "material": "PLA", "color": "Black",
        "ordered_at": (NOW - timedelta(days=20)).isoformat(),
    }])
    assert expired["rows"][0]["ordered"] is False and expired["rows"][0]["low"] is True
    cleared = ff.restock(rows, now=NOW, workspace=WorkspaceCost(), orders=[{
        "material": "PLA", "color": "Black",
        "ordered_at": NOW.isoformat(), "cleared": True,
    }])
    assert cleared["rows"][0]["ordered"] is False and cleared["rows"][0]["low"] is True


def test_pinned_row_stays_without_a_spool():
    stock = ff.restock([], now=NOW, workspace=WorkspaceCost(), orders=[{
        "material": "PETG", "color": "White", "pinned": True,
        "ordered_at": NOW.isoformat(),
    }])
    assert stock["rows"][0]["material"] == "PETG"
    assert stock["rows"][0]["pinned"] is True
    assert stock["total_label"] == "partial"


def test_copy_and_csv_match_the_rows():
    rows = ff.forecast([_record(1, 300)], [_spool(50, price=10)], now=NOW, low_days=14)
    stock = ff.restock(rows, now=NOW, days_on_hand=30, workspace=WorkspaceCost())
    text = ff.copy_text(stock)
    table = ff.csv_text(stock)
    assert "PLA Black" in text
    assert stock["rows"][0]["price_source"] in text
    assert table.splitlines()[1].startswith("PLA,Black,")
    assert "partial" in table or "complete" in table


def test_record_color_case_and_spacing_do_not_split_a_group():
    records = [_record(1, 300, color="black "), _record(2, 300, color="BLACK")]
    rows = ff.forecast(records, [_spool(600, color="Black")], now=NOW, low_days=14)
    assert len(rows) == 1
    assert rows[0]["color"] == "Black"
    assert rows[0]["used_30_g"] == 600
    assert rows[0]["days_left"] == 30.0


def test_a_record_that_names_its_spool_counts_under_that_spool():
    record = dict(_record(1, 300, color="Jet"), spoolman_spool_id=1)
    rows = ff.forecast([record], [_spool(600, color="Black")], now=NOW, low_days=14)
    assert [(row["material"], row["color"]) for row in rows] == [("PLA", "Black")]
    assert rows[0]["used_30_g"] == 300


def test_an_order_matches_its_row_whatever_the_color_case():
    rows = ff.forecast([_record(1, 900)], [_spool(100)], now=NOW, low_days=14)
    stock = ff.restock(rows, now=NOW, workspace=WorkspaceCost(), orders=[{
        "material": "pla", "color": "black", "ordered_at": (NOW - timedelta(days=1)).isoformat()}])
    assert len(stock["rows"]) == 1
    assert stock["rows"][0]["ordered"] is True and stock["rows"][0]["low"] is False


def test_csv_never_hands_a_spreadsheet_a_formula():
    payload = {"rows": [{"material": "=HYPERLINK(\"http://x\")", "color": "+1", "on_hand_g": 5.0,
                         "suggest_g": 10.0, "price_per_kg": None, "price_source": "@sum",
                         "line_total": None, "purchase_url": ""}],
               "total": None, "total_label": "partial"}
    import csv
    import io
    row = list(csv.reader(io.StringIO(ff.csv_text(payload))))[1]
    assert row[0].startswith("'=HYPERLINK")
    assert row[1] == "'+1" and row[5] == "'@sum"


def test_a_material_that_needs_no_restock_does_not_make_the_total_partial():
    """#2230: only a row on the list can leave a gap in the total."""
    plenty = _spool(5000, material="PETG", color="White", price=None)
    plenty["price"] = None
    plenty["filament"]["price"] = None
    records = [_record(1, 900), _record(1, 30, material="PETG", color="White")]
    rows = ff.forecast(records, [_spool(100, price=20), plenty], now=NOW)
    stock = ff.restock(rows, now=NOW, days_on_hand=30, workspace=WorkspaceCost())
    # PETG White has no price, but 5 kg covers the target, so it is not listed.
    assert [(row["material"], row["color"]) for row in stock["rows"]] == [("PLA", "Black")]
    assert stock["total"] == 16.0
    assert stock["total_label"] == "complete"


def test_copy_text_says_the_line_cost_the_flags_and_the_same_total_as_the_page():
    rows = ff.forecast([_record(1, 900)], [_spool(100, price=20)], now=NOW, low_days=14)
    stock = ff.restock(rows, now=NOW, days_on_hand=30, workspace=WorkspaceCost(), orders=[{
        "material": "PLA", "color": "Black", "pinned": True}])
    assert ff.copy_text(stock).splitlines() == [
        "PLA Black: 800.0 g (cover 30 days, minus 100 g on hand); "
        "20.0 per kg (spool price (Spoolman spool 1)); about 16.00 for this quantity; "
        "pinned, running low",
        "Total 16.00 (complete)",
    ]
