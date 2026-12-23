"""Issue #2230 section 5 (#1768): the Design view's setup messages in plain words."""
from __future__ import annotations

import copy
import re

import pytest

from print_handy.webui import catalog, designs, pages

from tests import test_webui_design_conversation as design_flow
from tests.test_webui_design_conversation import Browser, serve, stop

flow_cfg = design_flow.flow_cfg

NO_MODEL = {"llm": {"chat_url": "", "model": ""}}
CONFIG_SYNTAX = re.compile(
    r"\[\[?[a-z_.]+\]\]?|PRINT_HANDY__|\b(?:design|llm|webui)\.[a-z_]+|\b(?:chat_url|chat_enabled)\b")


@pytest.mark.parametrize(("change", "section", "names"), [
    ({"design": {"enabled": False}}, None, ("Design is turned off",)),
    ({"design": {"enabled": True, "model": ""}, **NO_MODEL}, "ai",
     ("llm.chat_url", "llm.model")),
    ({"design": {"enabled": "auto", "model": ""}, **NO_MODEL}, "ai",
     ("llm.chat_url", "llm.model")),
    ({"webui": {"chat_enabled": False}}, "webui", ("webui.chat_enabled",)),
])
def test_design_setup_messages_name_the_settings_section_not_its_keys(flow_cfg, change,
                                                                      section, names):
    cfg = copy.deepcopy(flow_cfg)
    for key, value in change.items():
        cfg[key] = dict(cfg.get(key) or {}, **value)
    if cfg["design"].get("enabled") == "auto":
        cfg["design"].pop("enabled")
    srv = serve(cfg)
    try:
        page = Browser(srv).page("/chat?view=design")
    finally:
        stop(srv)
    workshop = page.split('<section class="design-workshop"', 1)[1].split("</section>", 1)[0]
    whole = re.sub(r"<(style|script)\b.*?</\1>", "", page, flags=re.S)
    assert not CONFIG_SYNTAX.search(re.sub(r"<[^>]+>", " ", whole))
    if section is None:
        assert names[0] in workshop and "/config" not in workshop
        return
    # The section and field names are the Settings page's own.
    assert dict(pages.GROUPS)[section] in workshop
    assert f'href="/config?section={section}"' in workshop
    for field_id in names:
        assert catalog.field_by_id(field_id).label in workshop, field_id
        assert catalog.GROUP_OF[field_id] == section


def test_setup_steps_match_the_settings_page_names():
    assert dict(pages.GROUPS)["ai"] in designs.SETUP_STEPS
    for field_id in ("llm.chat_url", "llm.model"):
        assert catalog.field_by_id(field_id).label in designs.SETUP_STEPS
