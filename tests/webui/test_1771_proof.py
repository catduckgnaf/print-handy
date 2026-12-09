"""#1771 items that were built with no test through the page: each one here goes through the route."""
import html
import http.client
import json
import re
import threading
from contextlib import contextmanager
from pathlib import Path

from print_handy import settings
from print_handy.webui import catalog
from print_handy.webui import server as webui_server

_SNAPSHOT = {
    "version": "0.test", "host": "testhost", "ok": True,
    "printer": {"model": "flashforge.ad5x", "name": "Flashforge AD5X",
                "vendor": "flashforge", "connection": "moonraker"},
    "bot": {"platform": "discord", "mode": "standalone", "ok": True,
            "reason": "connected", "heartbeat": {}},
    "listener": {"required": False, "ok": True, "reason": "not required"},
    "spoolman": {"bundled": False, "url": "", "ok": None, "detail": ""},
    "services": {},
    "doctor": [{"label": "settings", "status": "ok", "detail": "fine"}],
}


def _idle_status(printer_id):
    return 200, {"ok": True, "id": printer_id, "name": printer_id, "model": "flashforge.ad5x",
                 "status": {"state": "idle", "filename": "", "progress": None,
                            "hotend_c": None, "bed_c": None, "detail": ""}}


def _no_spools(printer_id):
    return 200, {"ok": True, "id": printer_id, "slots": [], "shelf": [],
                 "spools": [], "conflicts": []}


def _load(tmp_path, *, paths="", webui="", extra="", environ=None):
    local = tmp_path / "local.yaml"
    local.write_text(f"paths:\n  state_home: {tmp_path}/hermes\n" + paths
                     + "webui:\n  enabled: true\n  port: 8765\n" + webui + extra,
                     encoding="utf-8")
    environ = {"PRINT_HANDY_CONFIG": str(local), **(environ or {})}
    return settings.load(local=local, environ=environ), environ


@contextmanager
def _running(data, environ, **funcs):
    funcs.setdefault("printer_status_func", _idle_status)
    srv = webui_server.make_server(data, environ=environ, port=0,
                                   snapshot_func=lambda: dict(_SNAPSHOT), **funcs)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        yield srv.server_address[1]
    finally:
        srv.shutdown()
        srv.server_close()


@contextmanager
def _seeded(tmp_path):
    """The synthetic seed the browser audit uses: records, an archive and a live fake Spoolman."""
    from tests.fixtures.webui_seeded import SeededWebUI

    with SeededWebUI(root=tmp_path / "seed") as seed:
        data, environ = _load(tmp_path)
        seed.configure(data)
        yield seed, data, environ


def _get(port, path):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        conn.request("GET", path)
        response = conn.getresponse()
        return response.status, response.read().decode("utf-8", "replace")
    finally:
        conn.close()


# -- #1764 Settings ------------------------------------------------------------

def test_1764_get_config_shows_basic_fields_and_folds_advanced_ones(tmp_path):
    data, environ = _load(tmp_path)
    with _running(data, environ, spools_view_func=_no_spools) as port:
        code, page = _get(port, "/config")
    assert code == 200
    assert 'id="field-search"' in page
    both = 0
    for chunk in page.split('<section class="config-group"')[1:]:
        chunk = chunk.split("</section>", 1)[0]
        fold = re.search(r'<details class="advanced-settings disclosure"[^>]*>', chunk)
        if fold is None:
            assert 'data-level="advanced"' not in chunk
            continue
        assert " open" not in fold.group(0)
        head, folded = chunk[:fold.start()], chunk[fold.end():]
        assert 'data-level="advanced"' not in head
        assert 'data-level="basic"' not in folded.split("</details>", 1)[0]
        if 'data-level="basic"' in head:
            both += 1
    assert both, "at least one section shows basic fields above its closed advanced fold"


def test_1764_get_config_names_the_variable_that_locks_a_field(tmp_path):
    data, environ = _load(tmp_path, environ={"PRINT_HANDY__VISUAL_WATCH__SENSITIVITY": "4"})
    with _running(data, environ, spools_view_func=_no_spools) as port:
        code, page = _get(port, "/config?section=camera")
    assert code == 200
    row = page.split('id="row-visual_watch.sensitivity"', 1)[1].split("</div>", 1)[0]
    assert "disabled" in row
    assert "PRINT_HANDY__VISUAL_WATCH__SENSITIVITY" in row


def test_1764_dockerfile_sets_no_setting_override_and_keeps_the_migration_notes():
    root = Path(__file__).resolve().parents[2]
    dockerfile = (root / "Dockerfile").read_text(encoding="utf-8")
    instructions = dockerfile.replace("\\\n", " ").splitlines()
    env_lines = [line for line in instructions if line.lstrip().upper().startswith("ENV ")]
    assert env_lines
    for line in env_lines:
        assert "PRINT_HANDY__" not in line, line
    assert "Migration: PRINT_HANDY__SERVICES__SPOOLMAN_URL is no longer forced" in dockerfile
    assert "PRINT_HANDY__BOT__MODE" in (root / "docs" / "SETTINGS.md").read_text(encoding="utf-8")


# -- #1765 Status page ----------------------------------------------------------

def test_1765_get_status_puts_the_one_debug_toggle_inside_advanced(tmp_path):
    data, environ = _load(tmp_path)
    with _running(data, environ, spools_view_func=_no_spools) as port:
        code, page = _get(port, "/")
    assert code == 200
    assert page.count('action="/debug"') == 1
    start = page.index('id="status-advanced"')
    summary = page.index("<summary>Advanced</summary>", start)
    debug = page.index("<h2>Debug log mode</h2>")
    assert start < summary < debug
    # Every fold opened between the Advanced summary and the toggle is closed again.
    between = page[summary:debug]
    assert between.count("<details") == between.count("</details>")
    assert "</details>" in page[debug:]


# -- #1766 Spools page ----------------------------------------------------------

def _spools_page(tmp_path, mutate=None):
    with _seeded(tmp_path) as (seed, data, environ):
        if mutate:
            mutate(seed)
        printer = settings.default_printer_id(data)
        with _running(data, environ) as port:
            code, page = _get(port, f"/spools/{printer}")
    assert code == 200
    return page


def _section(page, heading):
    return page.split(f"<h2>{heading}</h2>", 1)[1].split("<h2>", 1)[0]


def test_1766_nickname_shows_on_its_card_and_in_the_pickers(tmp_path):
    from print_handy.runtime import spool_sync

    def shelf_nickname(seed):
        seed.fake_spoolman.spools[21]["extra"][spool_sync.PH_NICKNAME_FIELD] = json.dumps(
            "Garage coffee")

    page = _spools_page(tmp_path, shelf_nickname)
    # The seeded nickname on loaded spool 20, slot 1.
    slot = page.split('id="slot-1"', 1)[1].split("</article>", 1)[0]
    assert "Weekend pink" in slot
    assert '<option value="1">Slot 1: Weekend pink' in page
    assert '<option value="20">Weekend pink' in page
    # A shelf spool's nickname on its own card and in the load pickers.
    cards = _section(page, "Spools")
    assert '<div class="sp-name">Garage coffee' in cards
    assign = _section(page, "Assign a spool to a slot")
    assert '<option value="21">Garage coffee' in assign


def test_1766_a_loaded_spool_is_not_repeated_in_the_spool_list(tmp_path):
    page = _spools_page(tmp_path)
    loaded = _section(page, "Loaded")
    cards = _section(page, "Spools")
    assign = _section(page, "Assign a spool to a slot")
    for spool_id, slot in ((20, 1), (30, 2), (31, 3), (32, 4)):
        assert f"#{spool_id} ·" in loaded.split(f'id="slot-{slot}"', 1)[1].split("</article>", 1)[0]
        assert f"#{spool_id} ·" not in cards
        assert f'<option value="{spool_id}">' not in assign
    articles = [part.split("</article>", 1)[0] for part in page.split("<article")[1:]]
    assert [part for part in articles if "Weekend pink" in part] == [
        part for part in articles if 'id="slot-1"' in part]
    for spool_id in (21, 22, 23, 24, 25):
        assert f"#{spool_id} ·" in cards


# -- #1768 Files tab ------------------------------------------------------------

def _sliced_job(archive, job_id, title):
    job = archive / job_id
    job.mkdir(parents=True)
    (job / "plate_1.gcode").write_text("G28\n", encoding="utf-8")
    (job / "JOB.json").write_text(json.dumps({"title": title, "gcode": "plate_1.gcode"}),
                                  encoding="utf-8")


def test_1768_repeat_slices_of_one_model_share_one_card_on_get_sliced(tmp_path):
    archive = tmp_path / "archive"
    _sliced_job(archive, "job-1", "Duplo swing")
    _sliced_job(archive, "job-2", "Benchy")
    _sliced_job(archive, "job-3", "Duplo swing")
    data, environ = _load(tmp_path, paths=f"  archive: {archive}\n")
    with _running(data, environ, spools_view_func=_no_spools) as port:
        code, page = _get(port, "/sliced")
    assert code == 200
    cards = page.split('<article class="card file-card">')[1:]
    assert len(cards) == 2
    swing = [card for card in cards if "Duplo swing" in card]
    assert len(swing) == 1
    assert 'href="/sliced/job-1/0"' in swing[0] and 'href="/sliced/job-3/0"' in swing[0]
    assert "Benchy" not in swing[0]
    assert "plate_1.gcode" not in page


def test_1768_files_pages_hide_no_column_with_seeded_long_titles(tmp_path):
    hidden = re.compile(r'class="[^"]*\bcol-mobile-hidden\b')
    with _seeded(tmp_path) as (_seed, data, environ):
        with _running(data, environ) as port:
            for path in ("/sliced", "/upload", "/sources", "/external-intake"):
                code, page = _get(port, path)
                assert code == 200, path
                assert not hidden.search(page), path
            _code, page = _get(port, "/sliced")
    assert "Long synthetic archive job title for multi-plate populated page" in page


# -- #1770 Printers and Firmware ------------------------------------------------

_ROSTER = ("printers:\n"
           "  - id: workshop-ad5x\n    name: Workshop AD5X\n    model: flashforge.ad5x\n"
           "  - id: fixture-klipper\n    name: Fixture Klipper\n    model: klipper.generic\n")


def _feed(monkeypatch):
    from print_handy import firmware_feed

    feed = firmware_feed.parse({
        "schema": firmware_feed.SCHEMA,
        "firmware": [{"id": "zmod", "name": "ZMod", "kind": "firmware",
                      "models": ["flashforge.ad5x"], "update": "Its own updater."}],
    })
    assert feed is not None
    monkeypatch.setattr(firmware_feed, "_shared", firmware_feed.FeedCache(fetcher=lambda: feed))


def _moonraker(monkeypatch):
    from print_handy import firmware_update
    from print_handy.webui import firmware_page

    def transport(method, path, body=None, timeout=None):
        if method == "GET" and path == firmware_update.UPDATE_STATUS_PATH:
            return {"result": {"busy": False, "version_info": {
                "klipper": {"version": "v0.12.0-289", "remote_version": "v0.12.0-310",
                            "channel": "stable", "configured_type": "git_repo"},
            }}}
        if method == "GET" and path == firmware_update.PRINT_STATE_PATH:
            return {"result": {"status": {"print_stats": {"state": "standby"}}}}
        raise AssertionError(f"unexpected Moonraker call: {method} {path}")

    monkeypatch.setattr(firmware_page, "_default_transport", lambda _data: lambda _pid: transport)


def test_1770_get_firmware_lists_owned_printers_before_the_collapsed_catalog(tmp_path, monkeypatch):
    _feed(monkeypatch)
    data, environ = _load(tmp_path, extra=_ROSTER)
    with _running(data, environ, spools_view_func=_no_spools) as port:
        code, page = _get(port, "/firmware")
    assert code == 200
    catalog_at = page.index("<summary>All firmware Print Handy follows</summary>")
    assert page.index("<h2>Workshop AD5X</h2>") < catalog_at
    assert page.index("<h2>Fixture Klipper</h2>") < catalog_at
    fold = page.rindex("<details", 0, catalog_at)
    assert " open" not in page[fold:catalog_at]


def test_1770_get_firmware_puts_the_channel_switch_inside_advanced(tmp_path, monkeypatch):
    _moonraker(monkeypatch)
    data, environ = _load(tmp_path, webui="  controls_enabled: true\n", extra=_ROSTER)
    with _running(data, environ, spools_view_func=_no_spools) as port:
        code, page = _get(port, "/firmware?printer=fixture-klipper")
        assert code == 200
        link = re.search(r'<a class="button" href="([^"]+)">Switch channel</a>', page)
        assert link, "controls are on, so the switch is offered"
        advanced = page.rindex("<summary>Advanced</summary>", 0, link.start())
        assert "</details>" not in page[advanced:link.start()]
        assert "Update channels" in page[advanced:link.start()]
        # The link opens the existing picker, which confirms before it changes anything.
        code, picker = _get(port, html.unescape(link.group(1)))
    assert code == 200
    assert "channel=beta" in picker


def test_1770_printers_and_firmware_pages_show_no_config_syntax(tmp_path, monkeypatch):
    _feed(monkeypatch)
    sections = {field.section for field in catalog.CATALOG}
    assert "printer" in sections and "webui" in sections
    data, environ = _load(tmp_path, extra=_ROSTER)
    with _running(data, environ, spools_view_func=_no_spools) as port:
        for path in ("/printers", "/firmware"):
            code, page = _get(port, path)
            assert code == 200, path
            assert "[[printers]]" not in page, path
            for section in sections:
                assert f"[{section}]" not in page, (path, section)


# -- #1756 Running-low forecast -------------------------------------------------

def _unknown_weights(seed):
    fake = seed.fake_spoolman
    fake.filaments[50] = {"id": 50, "name": "Teal", "material": "ASA", "color_hex": "008080",
                          "vendor": {"id": 1, "name": "Sunlu"}, "vendor_id": 1}
    # A group whose only spool has no weight, and a second Gray PETG spool with none.
    fake.spools[50] = fake._spool(50, 50, location="Shelf", remaining=None, initial=1000)
    fake.spools[51] = fake._spool(51, 41, location="Shelf", remaining=None, initial=1000)


def _running_low(page):
    return page.split('<section id="data-running-low">', 1)[1].split("</section>", 1)[0]


def _card(section, heading):
    return section.split(f"<h3>{html.escape(heading)}</h3>", 1)[1].split("</article>", 1)[0]


def test_1756_unknown_spool_weight_reads_unknown_and_stays_out_of_the_total(tmp_path):
    with _seeded(tmp_path) as (seed, data, environ):
        _unknown_weights(seed)
        with _running(data, environ) as port:
            code, body = _get(port, "/api/data")
            assert code == 200
            _code, page = _get(port, "/data")
    rows = {(row["material"], row["color"]): row
            for row in json.loads(body)["filament_forecast"]["rows"]}
    teal, gray = rows[("ASA", "Teal")], rows[("PETG", "Gray")]
    assert teal["on_hand_g"] is None and teal["reason"] == "weight unknown"
    # The known Gray PETG spools (740 g loaded, 999.999 g on the shelf) make the
    # total; the one with no weight is counted apart, never as zero.
    assert gray["on_hand_g"] == round(740 + 999.999, 1)
    assert gray["known_spools"] == 2 and gray["unknown_spools"] == 1
    section = _running_low(page)
    assert "weight unknown" in _card(section, "ASA Teal")
    assert "0 g on hand" not in _card(section, "ASA Teal")
    assert f"{gray['on_hand_g']} g on hand" in _card(section, "PETG Gray")


def test_1756_api_data_carries_the_running_low_numbers_the_data_page_shows(tmp_path):
    with _seeded(tmp_path) as (_seed, data, environ):
        with _running(data, environ) as port:
            code, body = _get(port, "/api/data")
            assert code == 200
            page_code, page = _get(port, "/data")
    assert page_code == 200
    forecast = json.loads(body)["filament_forecast"]
    assert forecast["state"] == "ok" and forecast["rows"]
    section = _running_low(page)
    for row in forecast["rows"]:
        card = _card(section, f"{row['material']} {row['color']}")
        held = "weight unknown" if row["on_hand_g"] is None else f"{row['on_hand_g']} g on hand"
        assert html.escape(f"{held}. {row['reason']}") in card
        assert f"Last 30 days {row['used_30_g']} g" in card
        assert f"last 90 days {row['used_90_g']} g" in card
    restock = forecast["restock"]
    total = "price unknown" if restock.get("total") is None else f"{restock['total']:.2f}"
    assert f"Total {total} ({restock.get('total_label') or 'partial'})" in section
