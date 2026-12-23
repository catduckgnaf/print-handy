"""Settings leftovers of the Web UI rebuild (#2230 section 5, from #1764).

Pinned here, each through the served page or the real write path:

* dangerous catalog fields say what they do, on the field, on the save
  review, and before a one-field save;
* the printer editor takes its labels and help from the catalog;
* the Settings pages say "Settings", name no config syntax and no help
  refers to the screen it is shown on;
* one backup per save, and only the newest few are kept;
* the Settings search reaches every section.
"""
import json
import os
import re
import tempfile
from pathlib import Path

import pytest

from print_handy import settings
from print_handy.webui import catalog, pages, printer_settings, walkthrough
from print_handy.webui import config as config_api
from tests import test_webui_config_page as config_page
from tests import test_webui_printer_settings as editor_page

CONFIG_SYNTAX = re.compile(r"\[\[?[A-Za-z0-9_.]+\]\]?")
# Fields that open access or let a browser or a chat command act on the
# printer. Removing the consequence from one of these fails here.
DANGEROUS = ("webui.controls_enabled", "webui.require_auth",
             "discord.approval_all_users", "firmware.forgex_apply")


class _Config(config_page.ConfigPageTests):
    """The config page helpers, without collecting that suite again."""

    __test__ = False

    def runTest(self):  # lets the helper class be instantiated on its own
        pass


@pytest.fixture
def config():
    helper = _Config()
    yield helper
    helper.doCleanups()


class _Editor(editor_page.PrinterSettingsPageTests):
    __test__ = False

    def runTest(self):
        pass


@pytest.fixture
def editor():
    helper = _Editor()
    yield helper
    helper.doCleanups()


def _row(body, field_id):
    return body.split(f'id="row-{field_id}"', 1)[1].split('id="row-', 1)[0]


# -- danger ---------------------------------------------------------------------

def test_dangerous_fields_carry_a_plain_consequence():
    for field_id in DANGEROUS:
        field = catalog.field_by_id(field_id)
        assert field.danger, field_id
        assert field.danger.endswith("."), field_id
        assert not CONFIG_SYNTAX.search(field.danger), field_id
    for field in catalog.CATALOG:
        if field.danger:
            assert field.level == "advanced", field.id


def test_a_dangerous_field_shows_its_consequence_on_the_settings_page(config):
    with tempfile.TemporaryDirectory() as tmp:
        port, _local, _environ = config.start(tmp)
        _code, body, _csrf = config.get_config(port, section="webui")
    for field_id in DANGEROUS:
        field = catalog.field_by_id(field_id)
        assert f'<p class="danger">{pages._esc(field.danger)}</p>' in _row(body, field_id), field_id
    # A field without a consequence shows none.
    assert 'class="danger"' not in _row(body, "webui.port")


def test_the_save_review_lists_the_consequence_of_each_dangerous_change(config):
    with tempfile.TemporaryDirectory() as tmp:
        port, local, environ = config.start(tmp)
        before = local.read_bytes()
        _code, _body, csrf = config.get_config(port)
        code, body = config.post(port, "/config/preview", config.browser_form(
            environ, csrf, **{"webui.controls_enabled": "true", "logging.level": "DEBUG"}))
        assert code == 200, body
        field = catalog.field_by_id("webui.controls_enabled")
        assert "<h2>Before you save</h2>" in body
        assert f"<li>{pages._esc(field.label)}: {pages._esc(field.danger)}</li>" in body
        review = body.split("<h2>Before you save</h2>", 1)[1].split("</ul>", 1)[0]
        assert review.count("<li>") == 1  # the harmless change is not listed as dangerous
        assert local.read_bytes() == before

        code, body = config.post(port, "/config/preview", config.browser_form(
            environ, csrf, **{"logging.level": "DEBUG"}))
        assert code == 200, body
        assert "Before you save" not in body


def test_a_one_field_save_of_a_dangerous_field_asks_first(config):
    def save(port, csrf, field_id, value, confirmed=False):
        pairs = [("_csrf", csrf), ("_field", field_id), (field_id, value)]
        if confirmed:
            pairs.append(("_confirmed", "yes"))
        code, body = config.post(port, "/config/field", pairs)
        return code, json.loads(body)

    with tempfile.TemporaryDirectory() as tmp:
        port, local, _environ = config.start(tmp)
        before = local.read_bytes()
        _code, _body, csrf = config.get_config(port)
        code, out = save(port, csrf, "webui.controls_enabled", "true")
        assert (code, out["ok"]) == (409, False)
        assert catalog.field_by_id("webui.controls_enabled").danger in out["confirm"]
        assert local.read_bytes() == before
        assert not list(Path(tmp).glob("*.bak-*"))
        code, out = save(port, csrf, "webui.controls_enabled", "true", confirmed=True)
        assert (code, out["changed"]) == (200, True)
        assert "controls_enabled: true" in local.read_text()
        # A field with no consequence still saves without a question.
        code, out = save(port, csrf, "logging.level", "DEBUG")
        assert (code, out["changed"]) == (200, True)


# -- one printer editor, catalog text only --------------------------------------

def test_printer_editor_text_is_the_catalog_fields_own():
    for connection, rows in printer_settings.ENTRY_CONNECTION_FIELDS.items():
        assert rows, connection
        address = catalog.field_by_id(catalog.PRINTER_URL_BY_CONNECTION[connection])
        assert rows[0][1:] == (address.label, address.help), connection
    serial = catalog.field_by_id("bambu.lan_serial")
    assert printer_settings.ENTRY_CONNECTION_FIELDS["bambulab_lan"][1] == (
        "lan_serial", serial.label, serial.help)
    # Only a Bambu Lab LAN printer has a serial field.
    assert [connection for connection, rows in printer_settings.ENTRY_CONNECTION_FIELDS.items()
            if any(key == "lan_serial" for key, _label, _help in rows)] == ["bambulab_lan"]
    entry_only = set()
    for key, (label, help_text) in printer_settings._ENTRY_LABELS.items():
        field = catalog.field_by_id(f"printer.{key}")
        if field is None:
            entry_only.add(key)
            assert not CONFIG_SYNTAX.search(help_text), key
            continue
        assert (label, help_text) == (field.label, field.help), key
    # The per-printer channel is the one entry key with no catalog field; its
    # text is in the catalog too.
    assert entry_only == {"chat_id"}
    assert printer_settings._ENTRY_LABELS["chat_id"] == catalog.PRINTER_ENTRY_TEXT["chat_id"]


def test_printer_settings_page_serves_catalog_help_for_a_roster_printer(editor):
    with tempfile.TemporaryDirectory() as tmp:
        port, _local, _environ = editor.start(tmp, editor_page.ROSTER)
        code, body, _csrf = editor.get_page(port, "mk4s")
    assert code == 200
    for field_id in ("printer.name", "printer.model", "prusa.link_host"):
        field = catalog.field_by_id(field_id)
        assert f'<p class="help">{pages._esc(field.help)}</p>' in body, field_id
    assert "Printer serial" not in body  # a PrusaLink printer has no Bambu serial field
    visible = re.sub(r"<(style|script)\b.*?</\1>", "", body, flags=re.S)
    assert not CONFIG_SYNTAX.search(re.sub(r"<[^>]+>", " ", visible))


def test_settings_printers_section_links_to_the_printer_editor(config):
    with tempfile.TemporaryDirectory() as tmp:
        port, _local, _environ = config.start(tmp)
        _code, body, _csrf = config.get_config(port, section="printers")
    section = body.split('id="group-printers"', 1)[1].split("</section>", 1)[0]
    assert '<a href="/printer-settings">Printer settings</a>' in section


# -- copy -----------------------------------------------------------------------

def test_no_help_refers_to_its_own_screen_or_to_configuration():
    own_screen = re.compile(r"walkthrough's|this (page|screen|tab)|Settings page|\bConfiguration\b")
    for field in catalog.CATALOG:
        assert not own_screen.search(field.help), field.id
        assert not own_screen.search(field.label), field.id
    for step, lead in walkthrough.STEP_LEADS.items():
        assert "Configuration" not in lead, step
        assert not CONFIG_SYNTAX.search(lead), step


def test_setup_login_step_points_at_the_setting_not_at_config_syntax():
    with tempfile.TemporaryDirectory() as tmp:
        local = Path(tmp) / "local.yaml"
        for require_auth in ("true", "false"):
            local.write_text(f"paths:\n  state_home: {tmp}/hermes\n"
                             f"webui:\n  enabled: true\n  port: 8765\n  require_auth: {require_auth}\n")
            environ = {"PRINT_HANDY_CONFIG": str(local)}
            data = settings.load(local=local, environ=environ)
            html = walkthrough._login_html(data, environ)
            assert "Configuration" not in html
            assert "require_auth" not in html
            assert not CONFIG_SYNTAX.search(html)
            assert '<a href="/config?section=webui">Web UI login</a> in Settings' in html
    assert catalog.field_by_id("webui.require_auth").label == "Web UI login"
    assert catalog.GROUP_OF["webui.require_auth"] == "webui"


def test_save_result_page_says_settings():
    html = pages.render_result_page([("logging", "level")], warnings=[])
    assert "Back to settings" in html
    assert "onfiguration" not in re.sub(r"<(style|script)\b.*?</\1>", "", html, flags=re.S)


# -- one backup per save, newest kept -------------------------------------------

def test_each_save_keeps_one_backup_and_only_the_newest_are_kept():
    keep = config_api.BACKUP_KEEP
    with tempfile.TemporaryDirectory() as tmp:
        local = Path(tmp) / "local.yaml"
        local.write_text("logging:\n  level: INFO\n")
        stamps = [f"20261201-0000{n:02d}" for n in range(keep + 3)]
        for n, stamp in enumerate(stamps):
            before = len(list(Path(tmp).glob("local.yaml.bak-*")))
            # Two keys in one save are still one write and one backup.
            config_api.write_changes(
                {"logging.level": "DEBUG" if n % 2 == 0 else "INFO",
                 "logging.retention_days": 10 + n},
                config_path=local, environ={}, timestamp=stamp)
            after = len(list(Path(tmp).glob("local.yaml.bak-*")))
            assert after == min(before + 1, keep)
            os.utime(Path(tmp) / f"local.yaml.bak-{stamp}", (1_000_000_000 + n, 1_000_000_000 + n))
        kept = sorted(path.name for path in Path(tmp).glob("local.yaml.bak-*"))
        assert kept == [f"local.yaml.bak-{stamp}" for stamp in stamps[-keep:]]


# -- search ---------------------------------------------------------------------

def test_settings_search_script_reaches_every_section(config):
    with tempfile.TemporaryDirectory() as tmp:
        port, _local, _environ = config.start(tmp)
        _code, body, _csrf = config.get_config(port)
    script = body.split('document.getElementById("field-search")', 1)[1].split("</script>", 1)[0]
    # Rows of both levels are filtered, a match opens its advanced fold, and
    # a section shows while it holds a match.
    assert 'querySelectorAll("[data-level]")' in script
    assert 'details.advanced-settings' in script and "d.open=true" in script
    assert '.config-group[data-section]' in script
    assert '[data-level]:not([hidden])' in script
    # Every section is in the page for the search to reach, each field once.
    for name, _heading in pages.GROUPS:
        assert f'id="group-{name}"' in body
    assert body.count('id="row-webui.controls_enabled"') == 1
