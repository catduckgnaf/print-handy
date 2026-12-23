"""Issue #2230 section 5 (#1763): the web chat's print confirmation carries the
intake's own labels, byte for byte and in the intake's order.

The Ready question is composed by the real prepared_intake flow (the slicer
and the printer are doubled, as in test_intake_support_precheck.py), asked
through the real web chat service and read back from GET /chat.
"""
import threading

import pytest

from print_handy.bot import runtime
from print_handy.core import link_intake, prepared_intake, printer_state
from print_handy.intake.fit_flow import SCALE_LABEL
from print_handy.jobs import slice as jobs_slice
from print_handy.runtime import _config
from print_handy.webui import server as webui_server

from .test_color_intake import state
from .test_intake_support_precheck import _warning_slice
from .test_intake_support_precheck import env  # noqa: F401  (pytest fixture)
from tests.bound_names import setattr_bound
from tests.test_webui_workflow import load_settings
from tests.webui.test_1771_chat_routes import answer_forms, browser, press, say, wait_chat

CANCEL = "Cancel print request"
PRINT_LABELS = [
    prepared_intake.SUPPORTS_RECOMMENDED_LABEL, prepared_intake.NO_SUPPORTS_LABEL,
    prepared_intake.SUPPORTS_NOT_RECOMMENDED_LABEL, prepared_intake.PRINT_NOW_LABEL,
    prepared_intake.PRINT_ANYWAY_RISK_LABEL, prepared_intake.SLICE_ANYWAY_RISK_LABEL,
    prepared_intake.PREHEAT_LABEL, prepared_intake.YOLO_GCODE_LABEL]


@pytest.fixture
def web(tmp_path, monkeypatch):
    data = load_settings(tmp_path)
    monkeypatch.setattr(_config, "_override", data)
    monkeypatch.setattr(printer_state, "load", lambda *args, **kwargs: state())
    srv = webui_server.make_server(data, environ={}, port=0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv, srv.server_address[1]
    service = getattr(srv, "chat_service", None)
    if service is not None:
        service.close()
    srv.shutdown()
    srv.server_close()


@pytest.mark.parametrize(("flagged", "expected"), [
    (False, [prepared_intake.PRINT_NOW_LABEL]),
    (True, [prepared_intake.SUPPORTS_RECOMMENDED_LABEL, prepared_intake.NO_SUPPORTS_LABEL]),
])
def test_the_confirmation_buttons_are_the_prepared_intake_constants(
        env, web, monkeypatch, flagged, expected):  # noqa: F811
    srv, port = web
    if flagged:
        setattr_bound(monkeypatch, jobs_slice, "slice_job", _warning_slice(env))
    real = prepared_intake.prepare_link

    async def fixture_intake(event, adapter, _state, _root, **_kwargs):
        return await real(event, adapter, state(), env.root, timeout=60)

    monkeypatch.setattr(prepared_intake, "prepare_link", fixture_intake)
    me = browser(port)
    say(srv, port, me, "https://www.printables.com/model/1-ghost")
    # One color, slot 1: the answers run_flow gives the same two questions.
    seen = set()
    for pick in (2, 0):
        page = wait_chat(port, me, lambda p: any(
            form["fields"]["clarify_id"] not in seen for form in answer_forms(p)))
        forms = [form for form in answer_forms(page) if form["fields"]["clarify_id"] not in seen]
        seen.add(forms[0]["fields"]["clarify_id"])
        assert press(port, me, forms[pick])[0] == 303
    page = wait_chat(port, me, lambda p: prepared_intake.BED_CLEAR_NOTE in p, timeout=60)
    forms = [form for form in answer_forms(page) if form["fields"]["clarify_id"] not in seen]
    ready = {form["fields"]["clarify_id"] for form in forms
             if form["button"] == expected[0]}
    assert len(ready) == 1
    labels = [form["button"] for form in forms if form["fields"]["clarify_id"] in ready]
    assert labels == [*expected, "Slice and Download", SCALE_LABEL, CANCEL]
    cancel = [form for form in forms if form["button"] == CANCEL][0]
    assert press(port, me, cancel)[0] == 303
    wait_chat(port, me, lambda p: not answer_forms(p))
    assert env.starts == []


def test_every_print_confirmation_label_reaches_the_page_unchanged(web, monkeypatch):
    srv, port = web

    async def ask_all(event, adapter, _state, _root, **_kwargs):
        await link_intake.ask(adapter, event.source, runtime.session_key(event.source),
                              "Ready to slice\n" + prepared_intake.BED_CLEAR_NOTE,
                              [*PRINT_LABELS, CANCEL], approval=True)
        return {"action": "skip", "reason": "test intake"}

    monkeypatch.setattr(prepared_intake, "prepare_link", ask_all)
    me = browser(port)
    say(srv, port, me, "https://www.printables.com/model/1-ghost")
    page = wait_chat(port, me, lambda p: answer_forms(p))
    assert [form["button"] for form in answer_forms(page)] == [*PRINT_LABELS, CANCEL]
