"""Web UI redesign (#875): Printers page with Add a printer, Settings tabs,
search and Restart setup, the Spools printer switcher."""
from print_handy import settings
from print_handy.webui import pages, printers_page, spools, walkthrough

ROSTER = """\
printers:
  - id: workshop-ad5x
    name: Workshop AD5X
    model: flashforge.ad5x
    moonraker_url: http://192.168.1.61:7125
"""


def _write(tmp_path, text=ROSTER):
    path = tmp_path / "local.yaml"
    path.write_text(text + f"paths:\n  state_home: {tmp_path}/h\n")
    return path


def test_add_printer_appends_through_the_roster_writer(tmp_path):
    path = _write(tmp_path)
    environ = {"PRINT_HANDY_CONFIG": str(path)}
    roster = settings.printers(settings.load(local=path, environ=environ))
    ok, message = printers_page.add(
        {"name": ["Garage AD5X"], "model": ["flashforge.ad5x"],
         "address": ["http://192.168.1.62:7125"], "routing": ["shared"]}, roster, environ=environ)
    assert ok, message
    after = settings.printers(settings.load(local=path, environ=environ))
    assert [entry["id"] for entry in after][0] == "workshop-ad5x"
    added = after[-1]
    assert added["name"] == "Garage AD5X"
    assert added["moonraker_url"] == "http://192.168.1.62:7125"
    assert "Restart" in message
    assert list(tmp_path.glob("local.yaml.*"))  # the backup is kept


def test_add_printer_restores_both_layers_if_activation_marker_cannot_be_written(
        tmp_path, monkeypatch):
    from print_handy import second_printer, setup_wizard

    local = _write(tmp_path, text="")
    user = tmp_path / "user.yaml"
    user.write_text("printer:\n  model: flashforge.ad5x\nservices:\n"
                    "  moonraker_url: http://first.example:7125\n")
    environ = {"PRINT_HANDY_CONFIG": str(local), "PRINT_HANDY_USER_CONFIG": str(user)}
    before = (local.read_bytes(), user.read_bytes())
    marker = second_printer.activation_path(local)
    prior_marker = '{"phase": "saved_restart_required"}\n'
    marker.write_text(prior_marker)
    real_write = setup_wizard._atomic_write

    def refuse_marker(path, text, mode):
        if path == marker:
            raise OSError("marker cannot be replaced")
        return real_write(path, text, mode)

    monkeypatch.setattr(setup_wizard, "_atomic_write", refuse_marker)
    roster = settings.printers(settings.load(environ=environ))
    ok, message = printers_page.add(
        {"name": ["Garage AD5X"], "model": ["flashforge.ad5x"],
         "address": ["http://second.example:7125"], "routing": ["shared"]},
        roster, environ=environ)
    assert not ok
    assert "previous settings were restored" in message
    assert (local.read_bytes(), user.read_bytes()) == before
    assert marker.read_text() == prior_marker


def test_legacy_slot_submit_says_nothing_was_saved(tmp_path):
    from types import SimpleNamespace
    from print_handy.webui import printer_handlers

    path = _write(tmp_path)
    environ = {"PRINT_HANDY_CONFIG": str(path)}
    cfg = settings.load(environ=environ)
    replies = []
    handler = SimpleNamespace(server=SimpleNamespace(webui_environ=environ),
                              _walkthrough_data=lambda: cfg,
                              _printers_page=lambda **kwargs: replies.append(kwargs))
    printer_handlers.printers_post(handler, {"stage": ["slots"], "slot_choice": ["empty"]})
    assert "No slot choice was saved" in replies[0]["notice"]
    page = printers_page.render(settings.printers(cfg), form_token="t")
    assert "Record slot choice" not in page
    assert 'href="/spools/workshop-ad5x"' in page


def test_add_printer_refuses_bad_input_without_writing(tmp_path):
    path = _write(tmp_path)
    before = path.read_text()
    environ = {"PRINT_HANDY_CONFIG": str(path)}
    for form in ({"model": ["flashforge.ad5x"]}, {"name": ["X"], "model": ["nope"]},
                 {"name": ["Lab A1"], "model": ["bambulab.a1"], "address": ["192.168.1.9"]}):
        ok, _message = printers_page.add(form, [], environ=environ)
        assert not ok
    assert path.read_text() == before


def test_bambu_entry_names_the_secret_variable_not_the_secret():
    entry, error = printers_page.build_entry(
        {"name": ["Lab A1"], "model": ["bambulab.a1"], "address": ["192.168.1.9"],
         "serial": ["00M00A000000000"]}, [])
    assert error is None and entry is not None
    assert entry["lan_access_code_env"] == "BAMBU_LAN_PASSWORD_LAB_A1"
    assert "lan_access_code" not in entry


def test_printers_page_renders_cards_and_the_add_form():
    html = printers_page.render([{"id": "workshop-ad5x", "name": "Workshop AD5X",
                                  "model": "flashforge.ad5x"}], form_token="t")
    assert 'href="/spools/workshop-ad5x"' in html
    assert 'action="/printers"' in html and 'name="model"' in html


def test_config_page_has_tabs_staged_save_and_restart_setup(tmp_path):
    path = _write(tmp_path)
    data = settings.load(local=path, environ={"PRINT_HANDY_CONFIG": str(path)})
    from print_handy.webui import config as config_api
    fields = config_api.read_fields(environ={"PRINT_HANDY_CONFIG": str(path)})
    html = pages.render_config_page(fields, data=data, form_token="t")
    assert 'class="pills config-tabs"' in html and 'href="/config?section=' in html
    assert "/config/save" in html and "/config/field" not in html  # edits wait for Save
    assert 'id="field-search"' in html and "Preview changes" not in html
    assert 'name="action" value="restart"' in html


def test_restart_setup_starts_again_without_a_redirect_loop(tmp_path):
    path = _write(tmp_path)
    data = settings.load(local=path, environ={"PRINT_HANDY_CONFIG": str(path)})
    walkthrough.save_state(data, {"step": 4, "done": True})
    assert not walkthrough.pending(data)
    walkthrough.restart(data)
    assert walkthrough.pending(data)
    assert not walkthrough.offer_once(data)  # already offered: banner only


def test_spools_page_switcher_only_with_more_than_one_printer():
    view = {"id": "a", "name": "A", "slots": [], "shelf": [], "spools": [], "conflicts": []}
    one = spools.render_spools_page(view, form_token="t", printers=[{"id": "a"}])
    assert "switcher" not in one
    two = spools.render_spools_page(view, form_token="t",
                                    printers=[{"id": "a"}, {"id": "b", "name": "B"}])
    assert 'class="switcher"' in two and 'href="/spools/b"' in two

