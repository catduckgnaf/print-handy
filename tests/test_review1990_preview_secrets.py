"""Printer setup previews must not disclose endpoint credentials."""
import pytest

from print_handy import roster_write, second_printer


@pytest.mark.parametrize(("key", "value", "expected"), [
    ("moonraker_url", "http://alice:secret@printer.example:7125/path?token=secret#secret",
     "http://printer.example:7125"),
    ("octoprint_url", "https://printer.example/api?apikey=secret", "https://printer.example"),
    ("lan_host", "user:secret@printer.example:1234", "printer.example:1234"),
    ("link_host", "http://[::1]:8080/a?password=secret", "http://[::1]:8080"),
    ("host", "http://[invalid?token=secret", "(endpoint hidden)"),
])
def test_preview_displays_origin_without_credentials(key, value, expected):
    row = roster_write._rows([{"id": "printer", key: value}], "home")[0]
    text = second_printer.preview_text({"before": [row], "after": [row]})
    assert row["endpoint"] == expected
    assert isinstance(text, str)
    assert "secret" not in text
    assert "alice" not in text
