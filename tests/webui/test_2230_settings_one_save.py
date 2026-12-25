"""One save for Settings, the printer editor and setup (#2230 section 5, from #1764).

Edits are staged in the page; ``POST /config/save`` writes them together. The
script's side runs in the browser smoke set; everything here goes through the
served pages and the real write path.
"""
import json
import re
import tempfile
from pathlib import Path
from urllib.parse import parse_qsl, urlencode

import pytest

from print_handy import settings
from print_handy.core import build_plate
from print_handy.webui import catalog, printer_settings, walkthrough
from print_handy.webui import config as config_api
from tests import test_webui_config_page as config_page
from tests import test_webui_printer_settings as editor_page
from tests import test_webui_walkthrough as setup_page

JSON_HEADERS = {**config_page.FORM_HEADERS, "Accept": "application/json"}


class _Config(config_page.ConfigPageTests):
    __test__ = False

    def runTest(self):
        pass


class _Editor(editor_page.PrinterSettingsPageTests):
    __test__ = False

    def runTest(self):
        pass


@pytest.fixture
def config():
    helper = _Config()
    yield helper
    helper.doCleanups()


@pytest.fixture
def editor():
    helper = _Editor()
    yield helper
    helper.doCleanups()


def _backups(tmp):
    return sorted(Path(tmp).glob("local.yaml.bak-*"))


def _staged(helper, port, csrf, changes, *, fields=None, confirmed=()):
    """Post staged edits as the page's script does; (code, answer)."""
    pairs = [("_csrf", csrf), ("_surface", "settings"),
             ("_fields", ",".join(changes if fields is None else fields))]
    pairs += [(name, value) for name, value in changes.items() if value is not None]
    pairs += [("_confirmed", question) for question in confirmed]
    code, body = helper.request(port, "POST", "/config/save", body=urlencode(pairs),
                                headers=JSON_HEADERS)
    return code, json.loads(body)


# -- the Settings page ----------------------------------------------------------

def test_staged_settings_land_in_one_write_with_one_backup(config):
    with tempfile.TemporaryDirectory() as tmp:
        port, local, _environ = config.start(tmp)
        _code, _body, csrf = config.get_config(port)
        code, answer = _staged(config, port, csrf, {
            "logging.level": "DEBUG", "spool.prompt_brand": None, "visual_watch.sensitivity": "4"})
        assert code == 200, answer
        assert answer["ok"] and answer["changed"]
        assert sorted(answer["saved"]) == ["logging.level", "spool.prompt_brand",
                                           "visual_watch.sensitivity"]
        text = local.read_text()
        assert "level: DEBUG" in text and "sensitivity: 4" in text
        assert "prompt_brand: false" in text  # named but absent is an unticked switch
        assert len(_backups(tmp)) == 1


def test_one_refused_value_holds_back_every_staged_edit(config):
    with tempfile.TemporaryDirectory() as tmp:
        port, local, _environ = config.start(tmp)
        before = local.read_bytes()
        _code, _body, csrf = config.get_config(port)
        code, answer = _staged(config, port, csrf, {
            "logging.level": "DEBUG", "visual_watch.sensitivity": "99"})
        assert (code, answer["ok"]) == (400, False)
        assert list(answer["errors"]) == ["visual_watch.sensitivity"]
        assert "at most 5" in answer["errors"]["visual_watch.sensitivity"]
        assert local.read_bytes() == before
        assert not _backups(tmp)


def test_a_staged_save_leaves_settings_it_does_not_name_alone(config):
    # Another tab saved a field after this page was opened: the staged save
    # posts only its own edits, so it cannot put the old value back.
    with tempfile.TemporaryDirectory() as tmp:
        port, local, environ = config.start(tmp)
        _code, _body, csrf = config.get_config(port)
        config_api.write_changes({"logging.level": "DEBUG"}, environ=environ)
        code, answer = _staged(config, port, csrf, {"visual_watch.sensitivity": "4"})
        assert code == 200, answer
        assert "level: DEBUG" in local.read_text()


@pytest.mark.parametrize("changes, fields, message", [
    ({"logging.level": "DEBUG"}, (), "does not name"),
    ({"logging.level": "DEBUG"}, ("webui.port",), "does not name"),
    ({"nope.nope": "1"}, None, "does not exist"),
])
def test_a_malformed_staged_save_is_refused(config, changes, fields, message):
    with tempfile.TemporaryDirectory() as tmp:
        port, local, _environ = config.start(tmp)
        before = local.read_bytes()
        _code, _body, csrf = config.get_config(port)
        code, answer = _staged(config, port, csrf, changes, fields=fields)
        assert (code, answer["ok"]) == (400, False)
        assert message in answer["error"] + " ".join(answer["errors"].values())
        assert local.read_bytes() == before


def test_a_setting_the_environment_locks_is_refused_by_name(config):
    with tempfile.TemporaryDirectory() as tmp:
        port, local, _environ = config.start(
            tmp, environ={"PRINT_HANDY__LOGGING__LEVEL": "WARNING"})
        before = local.read_bytes()
        _code, _body, csrf = config.get_config(port)
        code, answer = _staged(config, port, csrf, {
            "logging.level": "DEBUG", "visual_watch.sensitivity": "4"})
        assert code == 400
        assert list(answer["errors"]) == ["logging.level"]
        assert local.read_bytes() == before


def test_dangerous_staged_edits_are_asked_about_one_by_one(config):
    controls = catalog.field_by_id("webui.controls_enabled")
    approval = catalog.field_by_id("discord.approval_all_users")
    with tempfile.TemporaryDirectory() as tmp:
        port, local, _environ = config.start(tmp)
        before = local.read_bytes()
        _code, _body, csrf = config.get_config(port)
        both = {controls.id: "true", approval.id: "true", "logging.level": "DEBUG"}
        code, answer = _staged(config, port, csrf, both)
        questions = answer["confirm"]
        assert code == 409
        assert sorted(questions) == sorted(f"{f.label}: {f.danger}" for f in (controls, approval))
        # A yes to one question, or a bare yes, does not cover the other.
        for confirmed in (questions[:1], ["yes"]):
            code, answer = _staged(config, port, csrf, both, confirmed=confirmed)
            assert (code, answer["confirm"]) == (409, questions)
        assert local.read_bytes() == before and not _backups(tmp)
        code, answer = _staged(config, port, csrf, both, confirmed=questions)
        assert (code, answer["changed"]) == (200, True)
        assert "controls_enabled: true" in local.read_text()
        assert len(_backups(tmp)) == 1


def test_a_staged_address_that_moves_a_stored_key_is_asked_about(config):
    with tempfile.TemporaryDirectory() as tmp:
        port, local, environ = config.start(
            tmp, "notify:\n  ntfy_url: https://ntfy.example/topic\n",
            environ={"NTFY_ACCESS_TOKEN": "synthetic-key"})
        _code, _body, csrf = config.get_config(port)
        move = {"notify.ntfy_url": "https://other.example/topic"}
        code, answer = _staged(config, port, csrf, move)
        assert code == 409
        assert "ntfy.example" in answer["confirm"][0] and "other.example" in answer["confirm"][0]
        # The yes was for that host, not for whatever address comes next.
        code, _answer = _staged(config, port, csrf,
                                {"notify.ntfy_url": "https://third.example/topic"},
                                confirmed=answer["confirm"])
        assert code == 409
        assert "https://ntfy.example/topic" in local.read_text()
        code, answer = _staged(config, port, csrf, move, confirmed=answer["confirm"])
        assert (code, answer["changed"]) == (200, True)
        assert settings.load(local=local, environ=environ)["notify"]["ntfy_url"] == move["notify.ntfy_url"]


def test_the_save_endpoint_needs_the_form_token_and_a_known_page(config):
    with tempfile.TemporaryDirectory() as tmp:
        port, local, _environ = config.start(tmp)
        before = local.read_bytes()
        _code, _body, csrf = config.get_config(port)
        pairs = [("_surface", "settings"), ("_fields", "logging.level"), ("logging.level", "DEBUG")]
        code, _body = config.post(port, "/config/save", pairs)
        assert code == 403
        for headers in ({}, {"Accept": "application/json"}):
            code, body = config.post(port, "/config/save",
                                     [("_csrf", csrf), ("_surface", "nope"), *pairs[1:]], headers)
            assert code == 400
            assert "does not say which page" in body
        assert local.read_bytes() == before


def test_the_review_page_without_scripts_saves_through_the_same_endpoint(config):
    with tempfile.TemporaryDirectory() as tmp:
        port, local, environ = config.start(tmp)
        _code, _body, csrf = config.get_config(port)
        code, review = config.post(port, "/config/preview", config.browser_form(
            environ, csrf, **{"logging.level": "DEBUG"}))
        assert code == 200
        assert '<form method="post" action="/config/save">' in review
        code, body = config.post(port, "/config/save", config_page.hidden_inputs(review))
        assert code == 200 and "Restart required" in body
        assert "level: DEBUG" in local.read_text()
        assert len(_backups(tmp)) == 1


def test_settings_page_has_one_section_picker_and_one_section_list(config):
    with tempfile.TemporaryDirectory() as tmp:
        port, _local, _environ = config.start(tmp)
        _code, body, _csrf = config.get_config(port, section="camera")
    side, main = body.split('<div class="config-side">', 1)[1].split('<div class="config-main">', 1)
    picker = side.split('id="section-picker"', 1)[1].split("</select>", 1)[0]
    listed = re.findall(r'data-section="([^"]+)"', side)
    assert re.findall(r'<option value="([^"]+)"', picker) == listed
    assert re.findall(r'<option value="([^"]+)" selected', picker) == ["camera"]
    assert 'data-staged="changed"' in main and 'class="staged-bar"' in main
    # The narrow screen shows the picker and hides the list; 64rem swaps them.
    css, wide = body.split("@media (min-width: 64rem) {", 1)
    assert ".config-side .config-tabs { display: none; }" in css
    wide = wide.split("\n}\n", 1)[0]
    assert ".config-side .section-picker { display: none; }" in wide
    assert "flex-direction: column" in wide


# -- the printer editor ---------------------------------------------------------

def _printer_form(body, **overrides):
    """The pairs the printer page's whole-form save posts."""
    form = body.split('id="printer-settings-form"', 1)[1].split("</form>", 1)[0]
    pairs = re.findall(r'<input type="(?:hidden|text)"[^>]*? name="([^"]+)" value="([^"]*)"', form)
    for name, options in re.findall(r'<select id="[^"]+" name="([^"]+)"[^>]*>(.*?)</select>', form):
        pairs += [(name, value) for value in re.findall(r'<option value="([^"]*)" selected', options)]
    return [(name, overrides.pop(name, value)) for name, value in pairs]


def test_printer_editor_saves_through_the_one_endpoint(editor):
    with tempfile.TemporaryDirectory() as tmp:
        port, local, _environ = editor.start(tmp, editor_page.ROSTER)
        _code, body, _csrf = editor.get_page(port, "ad5x")
        assert 'action="/config/save"' in body and 'data-staged="all"' in body
        form = _printer_form(body, **{"entry.name": "Shed AD5X", "entry.chat_id": "333"})
        assert ("_surface", "printer") in form
        code, answer = editor.request(port, "POST", "/config/save", body=urlencode(form),
                                      headers=JSON_HEADERS)
        answer = json.loads(answer)
        assert (code, answer["ok"], answer["changed"]) == (200, True, True), answer
        text = local.read_text()
        assert "Shed AD5X" in text and "333" in text and "Desk Prusa" in text
        assert len(_backups(tmp)) == 1
        # The same form without a script still answers with the result page.
        form = _printer_form(body, **{"entry.name": "Yard AD5X"})
        code, page = editor.request(port, "POST", "/config/save", body=urlencode(form),
                                    headers=editor_page.FORM_HEADERS)
        assert code == 200 and "Restart required" in page


@pytest.mark.parametrize(("extra", "printer_id", "prefix"), [
    (editor_page.ZMOD, None, "printer"), (editor_page.ROSTER, "ad5x", "entry")])
def test_a_saved_printer_edit_can_be_put_back_before_a_restart(editor, extra, printer_id, prefix):
    """The server still runs with the settings it started with; the file holds the edit."""
    with tempfile.TemporaryDirectory() as tmp:
        port, local, environ = editor.start(tmp, extra)

        def fields():
            _code, body, _csrf = editor.get_page(port, printer_id)
            return dict(_printer_form(body))

        def save(**changes):
            _code, body, _csrf = editor.get_page(port, printer_id)
            code, answer = editor.request(port, "POST", "/config/save", headers=JSON_HEADERS,
                                          body=urlencode(_printer_form(body, **changes)))
            assert code == 200, answer
            return json.loads(answer)["changed"]

        def saved():
            data = settings.load(local=local, environ=environ)
            view = settings.view_for(printer_id, data) if printer_id else data
            return [float(side) for side in view["printer"]["bed_mm"]], build_plate.plate_temps_from_config(view)

        bed_x, bed_y, pla = f"{prefix}.bed_mm_x", f"{prefix}.bed_mm_y", f"{prefix}.plate_temps.PLA"
        first, start = fields(), saved()
        assert first[pla] == ""
        assert save(**{bed_x: "200", bed_y: "190", pla: "50"})
        assert saved() == ([200.0, 190.0], {"PLA": 50})
        # The page shows what is saved, and putting the first values back is a change.
        shown = fields()
        assert (shown[bed_x], shown[bed_y], shown[pla]) == ("200", "190", "50")
        assert save(**{bed_x: first[bed_x], bed_y: first[bed_y], pla: ""})
        assert saved() == start
        # Saving the page as it stands writes nothing.
        assert not save()


def test_printer_editor_refusals_and_questions_answer_the_script(editor):
    with tempfile.TemporaryDirectory() as tmp:
        port, local, _environ = editor.start(tmp, editor_page.ROSTER)
        before = local.read_bytes()
        _code, body, _csrf = editor.get_page(port, "mk4s")

        def save(*extra, **overrides):
            code, answer = editor.request(
                port, "POST", "/config/save", headers=JSON_HEADERS,
                body=urlencode([*_printer_form(body, **overrides), *extra]))
            return code, json.loads(answer)

        code, answer = save(**{"entry.bed_mm_x": "wide"})
        assert code == 400 and "entry.bed_mm_x" in answer["errors"]
        moved = {"entry.link_host": "attic.local"}
        code, answer = save(**moved)
        assert code == 409, answer
        assert "attic.local" in answer["confirm"][0]
        assert local.read_bytes() == before
        code, answer = save(*[("_confirmed", q) for q in answer["confirm"]], **moved)
        assert (code, answer["changed"]) == (200, True)
        assert "attic.local" in local.read_text()


@pytest.mark.parametrize("extra, printer_id", [
    (editor_page.ROSTER, "ad5x"), (editor_page.ROSTER, "mk4s"),
    (editor_page.ZMOD, None), (editor_page.BAMBU, None)])
def test_every_label_and_help_on_the_printer_editor_is_the_catalogs(extra, printer_id):
    texts = {(field.label, field.help) for field in catalog.CATALOG}
    texts |= set(catalog.PRINTER_ENTRY_TEXT.values())
    labels = {label for label, _help in texts}
    with tempfile.TemporaryDirectory() as tmp:
        local = Path(tmp) / "local.yaml"
        local.write_text(f"paths:\n  state_home: {tmp}/hermes\n{extra}")
        environ = {"PRINT_HANDY_CONFIG": str(local)}
        data = settings.load(local=local, environ=environ)
        model = printer_settings.build_model(
            data, printer_id or settings.default_printer_id(data), environ=environ)
    rows = [row for _heading, rows in model.sections for row in rows]
    assert "Chat channel" in {row.label for row in rows}
    for row in rows:
        assert row.label in labels, row
        if row.help:
            assert (row.label, row.help) in texts, row


# -- the walkthrough ------------------------------------------------------------

def test_setup_continue_uses_the_save_endpoint_on_steps_with_settings():
    for index, (step, _label) in enumerate(walkthrough.STEPS):
        actions = walkthrough._actions(index, step)
        assert ('formaction="/config/save"' in actions) == bool(walkthrough.STEP_FIELDS[step]), step
    # Setup asks no question, so no dangerous field may join a step.
    for fields in walkthrough.STEP_FIELDS.values():
        for field_id in fields:
            assert not catalog.field_by_id(field_id).danger, field_id


class _Setup(setup_page.PrinterNameShapeTests):
    """Posts the Printer step to the save endpoint, with a new Spoolman address."""

    __test__ = False

    def runTest(self):
        pass

    def request(self, port, method, path, body=None, headers=None):
        if method == "POST":
            pairs = [(name, value) for name, value in parse_qsl(body, keep_blank_values=True)
                     if name != "services.spoolman_url"]
            body = urlencode([*pairs, ("_surface", "walkthrough"),
                              ("services.spoolman_url", "http://spoolman.example:7912")])
            path = "/config/save"
        return super().request(port, method, path, body, headers)


def test_a_setup_step_with_a_name_and_a_setting_is_one_write():
    case = _Setup()
    try:
        with tempfile.TemporaryDirectory() as tmp:
            httpd, port, _data, local, environ = case.start(tmp, extra=setup_page.ROSTER_YAML)
            _code, _headers, page = case.request(port, "GET", "/walkthrough")
            assert 'name="_surface" value="walkthrough"' in page
            code, headers, body = case.post_printer_step(
                port, environ, httpd.session_store.form_token, "Shed AD5X")
            assert (code, headers.get("location")) == (303, "/walkthrough"), body
            saved = settings.load(local=local, environ={})
            assert settings.printers(saved)[0]["name"] == "Shed AD5X"
            assert saved["services"]["spoolman_url"] == "http://spoolman.example:7912"
            assert len(_backups(tmp)) == 1
    finally:
        case.doCleanups()


def test_the_older_save_addresses_still_answer(config, editor):
    with tempfile.TemporaryDirectory() as tmp:
        port, local, _environ = config.start(tmp)
        _code, _body, csrf = config.get_config(port)
        code, _body = config.post(port, "/config/field", [
            ("_csrf", csrf), ("_field", "logging.level"), ("logging.level", "DEBUG")])
        assert code == 200 and "level: DEBUG" in local.read_text()
    with tempfile.TemporaryDirectory() as tmp:
        port, local, _environ = editor.start(tmp, editor_page.ROSTER)
        _code, body, _csrf = editor.get_page(port, "ad5x")
        code, _body = editor.post(port, _printer_form(body, **{"entry.name": "Shed AD5X"}))
        assert code == 200 and "Shed AD5X" in local.read_text()
