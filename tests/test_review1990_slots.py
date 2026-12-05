"""The optional slot form must not claim that a dry-run choice was saved."""
from types import SimpleNamespace

import pytest

from print_handy.webui import printer_handlers


class Handler:
    def __init__(self):
        self.server = SimpleNamespace(webui_environ={})
        self.pages = []

    def _walkthrough_data(self):
        return {}

    def _printers_page(self, **kwargs):
        self.pages.append(kwargs)


@pytest.mark.parametrize("choice", ["new", "empty", "unknown", "invalid"])
def test_slot_choice_reports_not_saved(monkeypatch, choice):
    monkeypatch.setattr(printer_handlers.settings, "printers", lambda data: [])
    handler = Handler()
    printer_handlers.printers_post(handler, {
        "stage": ["slots"], "slot_printer": ["bench-u1"], "slot": ["1"],
        "slot_choice": [choice],
    })
    assert len(handler.pages) == 1
    page = handler.pages[0]
    message = (page.get("notice", "") + page.get("error", "")).lower()
    assert "no slot choice was saved" in message
    assert "stock was not reduced" in message
    assert "choice recorded" not in message


def test_existing_spool_submit_points_to_the_real_spools_page(monkeypatch):
    monkeypatch.setattr(printer_handlers.settings, "printers", lambda data: [])
    handler = Handler()
    printer_handlers.printers_post(handler, {
        "stage": ["slots"], "slot_printer": ["bench-u1"], "slot": ["1"],
        "slot_choice": ["existing"], "slot_spool": ["21"],
    })
    assert "No slot choice was saved" in handler.pages[0]["notice"]
    assert "Spools page" in handler.pages[0]["notice"]


def test_skipped_choice_remains_a_noop(monkeypatch):
    monkeypatch.setattr(printer_handlers.settings, "printers", lambda data: [])
    handler = Handler()
    printer_handlers.printers_post(handler, {"stage": ["slots"]})
    assert "No slot choice was saved" in handler.pages[0]["notice"]
    assert "Stock was not reduced" in handler.pages[0]["notice"]
