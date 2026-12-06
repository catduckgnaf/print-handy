"""Tests for shared Web UI button, field, control, and disclosure components (#1771, #1762)."""
from print_handy import settings
from print_handy.webui import config as config_api, cost_page, pages, shell


def test_shell_exports_and_renders_component_hierarchy():
    """shell exposes render_button, render_field, render_disclosure and shared CSS rules."""
    primary = shell.render_button("Save")
    secondary = shell.render_button("Cancel", kind="secondary")
    accent = shell.render_button("Calculate", kind="accent")
    danger = shell.render_button("Delete", kind="danger")
    link_btn = shell.render_button("Open", kind="secondary", href="/config")

    assert 'data-component="button"' in primary and 'type="submit"' in primary
    assert 'class="secondary"' in secondary
    assert 'class="accent"' in accent
    assert 'class="danger"' in danger
    assert '<a href="/config" class="button secondary" data-component="button">Open</a>' == link_btn
    assert "button.danger, .button.danger" in shell.CSS
    assert "details.disclosure" in shell.CSS

    field = shell.render_field(
        "Layer height",
        '<input class="control" id="f-lh" name="lh">',
        help_text="Default: 0.2 mm.",
        error_text="Must be positive.",
        label_for="f-lh",
        field_id="row-lh",
    )
    assert 'data-component="field"' in field
    assert 'id="row-lh"' in field
    assert '<label for="f-lh">Layer height</label>' in field
    assert '<p class="error">Must be positive.</p>' in field
    assert 'id="f-lh-help"' in field and "Default: 0.2 mm." in field
    assert 'aria-describedby="f-lh-help"' in field

    disc = shell.render_disclosure("Advanced", "<p>Hidden body</p>")
    disc_open = shell.render_disclosure("Diagnostics", "<p>Body</p>", open=True)
    assert '<details class="disclosure" data-component="disclosure"><summary>Advanced</summary>' in disc
    assert 'data-component="disclosure" open>' in disc_open


def test_cost_page_uses_shared_field_disclosure_and_button_components():
    """Print cost calculator renders every field, Advanced disclosure, and submit buttons via shell components."""
    page = cost_page.render_cost_page(settings.load())
    assert page.count('data-component="field"') >= len(cost_page.FIELDS) + 1
    assert 'data-component="disclosure"' in page
    assert "<summary>Advanced</summary>" in page
    assert 'data-advanced' in page
    assert 'class="control"' in page
    assert 'class="secondary" data-component="button">Read file</button>' in page
    assert 'class="accent" data-component="button">Calculate cost</button>' in page


def test_settings_page_uses_shared_field_disclosure_and_button_components():
    """Settings page renders fields, Diagnostics disclosure, and buttons via shell components."""
    data = settings.load()
    values = config_api.read_fields()
    page = pages.render_config_page(values, data=data, form_token="tok", section="logging")
    assert 'data-component="field"' in page
    assert 'id="row-logging.level"' in page
    assert 'class="disclosure" data-component="disclosure" open' in page
    assert "<summary>Diagnostics</summary>" in page
    assert 'class="button secondary" download data-component="button">Download diagnostics</a>' in page
    assert 'class="accent" data-component="button">Review and save changes</button>' in page
    assert 'class="secondary" data-component="button">Restart setup</button>' in page
