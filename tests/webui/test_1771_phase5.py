"""Acceptance checks for the #1771 sections this change finishes."""
import tempfile
from pathlib import Path

from print_handy import printers, settings
from print_handy.core import readiness_levels
from print_handy.webui import (
    cost_page,
    dashboard,
    data as data_module,
    data_page,
    firmware_page,
    printers_page,
    shell,
    status,
)
from print_handy.webui import server


def test_data_page_has_one_filter_bar_and_no_inline_styles():
    from print_handy.core import print_stats
    record = {"print_number": 1, "title": "Part", "status": "completed",
              "printer": "Garage", "started_at": "2026-03-02T10:00:00Z",
              "print_duration_seconds": 1200, "filament_used_g": 40}
    stats = print_stats.aggregate([record])
    sections = data_page.render_sections(stats)
    assert "style=" not in sections
    page = data_module.render_data_page({}, {"ok": True, **stats, "skipped_records": [],
                                             "years_available": [2026], "year": 2026})
    assert page.count('class="data-filter-bar"') == 1
    assert 'href="/data?year=2026"' in page
    assert page.count('class="dp-years data-year-nav"') == 1


def test_data_filter_applies_on_change_and_keeps_a_no_js_submit():
    payload = {"year": 2026, "years_available": [2026],
               "filters": {"user": "", "printer": ""},
               "filter_options": {"starters": [{"key": "discord:1", "label": "Ada", "prints": 2}],
                                  "printers": [{"name": "Garage", "prints": 2}]}}
    form = data_module._filter_form("/data", payload, year=2026, period=True)
    assert 'onchange="this.form.requestSubmit()"' in form or 'onchange="this.requestSubmit()"' in form
    assert "<noscript><button type=\"submit\">Apply</button></noscript>" in form
    assert 'name="user"' in form and 'name="printer"' in form
    assert 'href="/data?year=2026"' in form


def test_cost_result_is_a_card_and_the_button_is_last_and_sticky():
    data = settings.load()
    page = cost_page.render_cost_page(data)
    assert page.index('id="cost-file"') < page.index('name="amount"')
    assert page.index("<summary>Wattage presets</summary>") < page.index(">Calculate cost</button>")
    assert 'class="cost-submit"' in page
    assert ".cost-submit" in shell.CSS and "position: sticky" in shell.CSS
    form = {"technology": ["fdm"], "amount": ["50"], "hours": ["3"], "parts": ["1"],
            "price_per_kg": ["20"]}
    job, profile, workspace = cost_page.job_from_form(form, data)
    from print_handy.core import cost
    result = cost.compute(job, profile, workspace)
    priced = cost_page.render_cost_page(data, form=form, result=result)
    assert 'id="cost-result"' in priced and "Price source:" in priced
    assert 'aria-describedby="cost-price_per_kg-help"' in priced


def test_convert_cost_line_is_off_unless_opted_in():
    from print_handy.webui import convert
    data = settings.load()
    assert convert._cost_text(data, None, 12.5, 3600) is None
    opted = {**data, "cost": {**(data.get("cost") or {}), "ready_card_estimate": True}}
    text = convert._cost_text(opted, None, 12.5, 3600)
    assert text and text.startswith("USD ")


def test_status_headline_links_to_the_fix_when_no_address_is_configured():
    with tempfile.TemporaryDirectory() as tmp:
        local = Path(tmp) / "local.yaml"
        local.write_text(f"paths:\n  state_home: {tmp}/hermes\n")
        data = settings.load(local=local, environ={})
    state = status.printer_address_state(data)
    assert state["configured"] is False
    assert state["fix"].startswith("/printers")
    snap = {"version": "0", "host": "h", "ok": True,
            "printer": {"name": "AD5X", "model": "flashforge.ad5x", "connection": "moonraker"},
            "bot": {"platform": "discord", "mode": "standalone", "reason": "ok", "heartbeat": {}},
            "listener": {"required": False, "ok": True, "reason": ""},
            "spoolman": {"bundled": False, "url": "", "ok": None, "detail": ""},
            "services": {}, "doctor": [], "printer_address": state}
    page = server.render_status_html(snap)
    assert "All good" not in page
    assert "No printer address" in page
    assert 'href="/printers#add"' in page
    assert "<summary>Advanced</summary>" in page
    if "Debug log mode" in page:
        assert page.index("<h2>Debug log mode</h2>") > page.index("<summary>Advanced</summary>")


def test_unavailable_printer_is_one_row_without_a_ring_or_dash_tiles():
    card = {"id": "p", "name": "Garage", "state": "unavailable",
            "detail": "no Moonraker URL is configured", "live": {}}
    html = dashboard._card(card)
    assert "Printer unavailable" in html
    assert "no Moonraker URL is configured" in html
    assert "ring-wrap" not in html and "temp-box" not in html and "—" not in html
    assert 'href="/printers"' in html


def test_status_address_table_covers_every_registered_connection(tmp_path):
    connections = {model.vendor.connection for model in printers.MODELS.values()
                   if model.vendor is not None} - {"offline"}
    assert connections == set(status._ADDRESS_KEYS)
    assert set(status._ADDRESS_KEYS.values()) <= set(readiness_levels._ADDRESS_KEYS)

    for connection, address_key in status._ADDRESS_KEYS.items():
        model_key = next(key for key, model in printers.MODELS.items()
                         if model.vendor is not None and model.vendor.connection == connection)
        value = "printer.invalid" if address_key in {"host", "lan_host", "link_host"} else "http://printer.invalid"
        for address, expected in ((None, False), (value, True)):
            local = tmp_path / f"{connection}-{int(expected)}.yaml"
            address_line = f"    {address_key}: {address}\n" if address else ""
            serial_line = "    lan_serial: testserial\n" if address and address_key == "lan_host" else ""
            local.write_text(f"printers:\n  - id: {connection}\n    model: {model_key}\n{address_line}{serial_line}")
            data = settings.load(local=local, environ={})
            assert status.printer_address_state(data)["configured"] is expected, connection


_HEALTHY_SNAP = {
    "version": "0", "host": "h", "ok": True,
    "printer": {"name": "AD5X", "model": "flashforge.ad5x", "connection": "moonraker"},
    "bot": {"platform": "discord", "mode": "standalone", "reason": "ok", "heartbeat": {}},
    "listener": {"required": False, "ok": True, "reason": ""},
    "spoolman": {"bundled": False, "url": "", "ok": None, "detail": ""},
    "services": {}, "doctor": [{"label": "settings", "status": "ok", "detail": "fine"}],
    "components": {"ready": True},
}


def _health_tiles(*live_states, ready=True):
    """The Status page health row for one printer per state, through the page render."""
    by_id = {f"p{index}": state for index, state in enumerate(live_states)}

    def status_for(printer_id):
        return 200, {"ok": True, "id": printer_id, "name": printer_id, "model": "flashforge.ad5x",
                     "status": {"state": by_id[printer_id], "filename": "", "progress": None,
                                "hotend_c": None, "bed_c": None,
                                "detail": "no Moonraker URL is configured"}}

    def spools_for(printer_id):
        return 200, {"ok": True, "id": printer_id, "slots": [], "shelf": [],
                     "spools": [], "conflicts": []}

    roster = "".join(f"  - id: {pid}\n    name: {pid}\n    model: flashforge.ad5x\n"
                     for pid in by_id)
    snap = {**_HEALTHY_SNAP, "components": {"ready": ready}}
    with tempfile.TemporaryDirectory() as tmp:
        local = Path(tmp) / "local.yaml"
        local.write_text(f"paths:\n  state_home: {tmp}/hermes\n  records_vault: {tmp}/vault\n"
                         f"printers:\n{roster}")
        data = settings.load(local=local, environ={})
        dash = dashboard.build_dashboard(data, status_for=status_for, spools_for=spools_for,
                                         history=dashboard.TempHistory())
        assert [card["state"] for card in dash["cards"]] == list(live_states)
        page = server.render_status_html(snap, dashboard=dash)
    return page.split('<div class="dash-health">', 1)[1].split("</div></div>", 1)[0]


def test_health_row_never_says_checks_passed_beside_an_unavailable_printer():
    """Review on #2025: every printer unavailable, snapshot ok, no doctor failure."""
    tiles = _health_tiles("unavailable")
    assert "Printer unavailable" in tiles
    assert "Checks passed" not in tiles


def test_health_row_says_checks_passed_when_the_printer_answers():
    tiles = _health_tiles("idle")
    assert "Checks passed" in tiles
    assert "Printer unavailable" not in tiles


def test_health_row_never_says_checks_passed_beside_one_unavailable_printer_of_several():
    """Second review on #2025: a mixed roster, snapshot ok, no doctor failure."""
    tiles = _health_tiles("idle", "unavailable")
    assert "1 printer unavailable" in tiles
    assert 'href="/printers"' in tiles
    assert "Checks passed" not in tiles


def test_health_row_counts_every_unavailable_printer_in_a_mixed_roster():
    tiles = _health_tiles("unavailable", "printing", "unavailable")
    assert "2 printers unavailable" in tiles
    assert "Checks passed" not in tiles


def test_health_row_never_says_checks_passed_beside_not_ready_in_a_mixed_roster():
    tiles = _health_tiles("idle", "unavailable", ready=False)
    assert "1 printer unavailable" in tiles and "Not ready" in tiles
    assert "Checks passed" not in tiles


def test_unreadable_roster_is_logged_and_not_reported_as_missing(monkeypatch, caplog):
    def broken(_data):
        raise ValueError("roster exploded")

    monkeypatch.setattr(status.settings, "printers", broken)
    with caplog.at_level("WARNING", logger=status.log.name):
        state = status.printer_address_state({})
    assert state == {"configured": True, "fix": "/printers#add"}
    assert "roster exploded" in caplog.text


def test_desktop_status_card_is_two_columns():
    desktop = shell.CSS.split("@media (min-width: 64rem)", 1)[1]
    rule = desktop.split(".dash-top", 1)[1].split("}", 1)[0]
    assert "grid-template-columns" in rule
    assert "minmax(0, 1.2fr)" in rule


def test_printer_card_hides_the_id_and_shows_a_snapshot_job():
    page = printers_page.render(
        [{"id": "workshop-ad5x", "name": "Workshop", "model": "flashforge.ad5x"}],
        form_token="t",
        live_by_id={"workshop-ad5x": {"state": "idle", "last_job": "Benchy"}})
    card = page.split('class="card printer-card"')[1].split("<h2")[0]
    assert "<h2>Printers</h2>" not in page
    assert "Last job: Benchy" in card and "Idle" in card
    advanced = card.split("<summary>Advanced</summary>", 1)[1]
    assert "workshop-ad5x" in advanced and 'class="mono"' in advanced
    assert 'class="mono"' not in card.split("<summary>Advanced</summary>", 1)[0]
    assert 'class="field bambu-only"' in page
    assert "form.printer-add .bambu-only { display: none; }" in shell.CSS
    assert 'data-connection="bambulab_lan"' in page
    idle_file = printers_page.render(
        [{"id": "workshop-ad5x", "name": "Workshop", "model": "flashforge.ad5x"}],
        form_token="t",
        live_by_id={"workshop-ad5x": {"state": "idle", "filename": "benchy.gcode"}})
    assert '<p class="muted" title="benchy.gcode">Last job: benchy</p>' in idle_file
    assert "Current job:" not in idle_file


def test_firmware_catalog_is_collapsed_and_has_no_config_syntax():
    from print_handy import firmware_feed
    with tempfile.TemporaryDirectory() as tmp:
        local = Path(tmp) / "local.yaml"
        local.write_text(f"paths:\n  state_home: {tmp}/hermes\n")
        data = settings.load(local=local, environ={})
    feed = firmware_feed.parse({
        "schema": 1,
        "firmware": [{"id": "zmod", "name": "ZMod", "kind": "firmware",
                      "models": ["flashforge.ad5x"], "update": "Its own updater."}],
    })
    page = firmware_page.render_firmware_page(data, feed=feed)
    marker = "<summary>All firmware Print Handy follows</summary>"
    assert marker in page
    assert " open" not in page[page.index(marker) - 80:page.index(marker)]
    assert "[firmware]" not in page and "[webui]" not in page
