"""Shared responsive table helper and raw-<table> guard tests (#1762)."""
from pathlib import Path
import re
import tempfile

from print_handy import settings
from print_handy.webui import (
    cost_page,
    firmware_page,
    shell,
    sliced,
    sources,
    upload,
)


def test_no_raw_table_tags_outside_shell_helper():
    """Every Web UI module renders tables exclusively through shell.render_table / render_kv_table."""
    webui_dir = Path(__file__).resolve().parent.parent / "print_handy" / "webui"
    offenders = []
    for path in sorted(webui_dir.glob("*.py")):
        if path.name == "shell.py":
            continue
        text = path.read_text(encoding="utf-8")
        if re.search(r"<table\b", text, re.I):
            offenders.append(path.name)
    assert not offenders, f"raw <table> tags found outside shell.py: {offenders}"


def test_render_table_emits_data_labels_and_phone_card_css():
    """render_table adds data-label attributes and phone CSS stacks rows as cards."""
    markup = shell.render_table(
        ("Name", "Amount", ("Actions", "")),
        [(("widget.3mf", 'class="wrap-anywhere"'), "12 g", "<button>Go</button>")],
        table_class="sample-table",
    )
    assert 'data-table-helper="1"' in markup
    assert 'class="data-table sample-table"' in markup
    assert 'data-label="Name"' in markup
    assert 'class="wrap-anywhere"' in markup
    assert 'data-label="Amount"' in markup
    assert 'data-label="Actions"' in markup
    assert "data-hidden-columns-cue" not in markup

    mobile_css = shell.CSS.split("@media (max-width: 40rem)", 1)[1]
    assert ".table-wrap table.data-table thead { display: none; }" in mobile_css
    assert "content: attr(data-label);" in mobile_css
    assert ".table-wrap table.data-table td" in mobile_css
    assert ".table-wrap table.data-table td a," in mobile_css


def test_render_table_mobile_hidden_emits_visible_cue():
    """Hiding a column on mobile emits a visible cue naming the hidden column(s)."""
    markup = shell.render_table(
        ("Print", "Status", "Internal ID", "Notes"),
        [("benchy", "ok", "job-999", "clean")],
        mobile_hidden=(2, 3),
    )
    assert 'class="col-mobile-hidden"' in markup
    assert 'data-hidden-columns-cue="1"' in markup
    assert "Internal ID, Notes" in markup
    assert "job-999" in markup
    assert ".table-hidden-cue { display: none; }" in shell.CSS
    mobile_css = shell.CSS.split("@media (max-width: 40rem)", 1)[1]
    assert ".table-hidden-cue {" in mobile_css
    assert ".table-wrap table.data-table td.col-mobile-hidden" in mobile_css


def test_render_kv_table_stacks_on_mobile():
    """render_kv_table renders table.rows inside .table-wrap and stacks th above td on phone."""
    markup = shell.render_kv_table([("Version", "2.4.0"), ("Host", "printer.local")])
    assert 'data-table-helper="1"' in markup
    assert 'class="rows"' in markup
    assert '<th scope="row">Version</th><td>2.4.0</td>' in markup
    mobile_css = shell.CSS.split("@media (max-width: 40rem)", 1)[1]
    assert ".table-wrap table.rows" in mobile_css


def test_rendered_pages_use_table_helper_end_to_end():
    """Representative Web UI pages render tables via data-table-helper="1"."""
    with tempfile.TemporaryDirectory() as tmp:
        cfg_file = Path(tmp) / "local.yaml"
        cfg_file.write_text(
            f"paths:\n  state_home: {tmp}/hermes\n  records_vault: {tmp}/vault\n"
            "webui:\n  enabled: true\n  port: 8765\n",
            encoding="utf-8",
        )
        data = settings.load(local=cfg_file, environ={})
        upload.save_upload(data, "a_very_long_model_filename_test.3mf", b"PK\x03\x04" + b"0" * 32)
        upload.create_link(data)

        upload_html = upload.render_upload_page(data, form_token="tok")
        assert upload_html.count('data-table-helper="1"') == 2
        assert upload_html.count("<table") == 2
        assert 'data-label="File"' in upload_html

        sources_html = sources.render_sources_page()
        assert 'data-table-helper="1"' in sources_html
        assert 'data-label="Source"' in sources_html

        sliced_html = sliced.render_sliced_page([
            {
                "job_id": "job1",
                "title": "LongTitle.3mf",
                "when": "2026-12-05 12:00",
                "mtime": 0,
                "has_source": False,
                "settings_report": False,
                "plates": [{"index": 0, "name": "plate_1.gcode", "size": 2048}],
            }
        ])
        assert 'data-table-helper="1"' in sliced_html
        assert 'data-label="Model"' in sliced_html

        fw_html = firmware_page.render_firmware_page(data)
        if "<table" in fw_html:
            assert 'data-table-helper="1"' in fw_html

        cost_html = cost_page.render_cost_page(data, history="")
        assert "<table" not in cost_html or 'data-table-helper="1"' in cost_html


def test_render_table_two_column_row_with_decorated_second_cell():
    """A 2-column row whose second cell is (html, attrs) renders two cells, never row attrs."""
    markup = shell.render_table(
        ("Setting", "Value"),
        [("name", ("value", 'class="wrap-anywhere"'))],
    )
    assert '<tr><td data-label="Setting">name</td>' in markup
    assert '<td data-label="Value" class="wrap-anywhere">value</td></tr>' in markup
