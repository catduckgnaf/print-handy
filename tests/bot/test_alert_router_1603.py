"""Alert action buttons are ordinary router rows (#1603).

The pause, resume, cancel, acknowledge and mute buttons used to be a
special final case after the _BUTTON_ROUTES table because their
approver rule depends on the parsed action. The table's needs_approver
now accepts a callable of the parsed row, so the alert row dispatches
like every other row: acknowledge and mute need only an allowed user,
every other action needs an approver (may_start includes the allowed
check, so the old allowed-then-approver order is preserved).
"""
import asyncio
import sys
from types import SimpleNamespace as S

import pytest

from print_handy.runtime import print_alert_buttons as pab
from tests.runtime.test_print_next import Interaction, load_plugin


def _install(monkeypatch, adapter):
    class Button:
        def __init__(self, **kw):
            self.__dict__.update(kw)

    class View:
        def __init__(self, timeout=None):
            self.items = []

        def add_item(self, item):
            self.items.append(item)
    monkeypatch.setitem(sys.modules, 'discord', S(ui=S(View=View, Button=Button),
                                                  ButtonStyle=S(success=3, danger=4, primary=1)))
    handlers = {}
    bot = S(add_listener=lambda fn, name: handlers.update({name: fn}))
    load_plugin().alert_button_handlers(bot, adapter)
    return handlers['on_interaction']


def _adapter():
    return S(is_allowed_user=lambda uid, user, guild=None, channel_ids=None: True,
             may_approve_id=lambda uid: uid == '42')


def _click(custom_id, user_id):
    click = Interaction(custom_id)
    click.user = S(id=user_id, bot=False, display_name='op')

    async def _noop(*a, **k):
        return None
    click.message = S(id='m1', edit=_noop)
    return click


def _rig(tmp_path, monkeypatch):
    monkeypatch.setattr(pab, 'STATE', tmp_path / 'alerts.json')
    on_interaction = _install(monkeypatch, _adapter())
    calls = []

    def handle_click(action, alert):
        calls.append((action, alert))
        return 'Done.'
    monkeypatch.setattr(pab, 'handle_click', handle_click)
    return on_interaction, calls


def test_alert_resume_refuses_a_non_approver_before_claiming(tmp_path, monkeypatch):
    on_interaction, calls = _rig(tmp_path, monkeypatch)
    aid = pab.record('paused', '')
    click = _click(f'pbalert:resume:{aid}', user_id=7)
    asyncio.run(on_interaction(click))
    assert calls == []
    assert ('send', 'Not allowed. Nothing changed.') in click.out
    # The refusal happens before the claim: the alert is still takeable.
    assert pab.take(aid)


def test_alert_acknowledge_needs_only_an_allowed_user(tmp_path, monkeypatch):
    on_interaction, calls = _rig(tmp_path, monkeypatch)
    aid = pab.record('paused', '')
    click = _click(f'pbalert:acknowledge:{aid}', user_id=7)
    asyncio.run(on_interaction(click))
    assert [action for action, _alert in calls] == ['acknowledge']
    assert ('followup', 'Done.') in click.out


REFUSED = ('send', 'Not allowed. Nothing changed.')


@pytest.mark.parametrize('action, kind', [
    ('go', 'plate-confirm'), ('spool', 'plate-spool'), ('material', 'start-material')])
def test_plate_buttons_that_start_a_print_refuse_a_non_approver(tmp_path, monkeypatch, action, kind):
    on_interaction, _calls = _rig(tmp_path, monkeypatch)
    aid = pab.record(kind, '')
    click = _click(f'{pab.PLATE_PREFIX}:{action}:{aid}', user_id=7)
    asyncio.run(on_interaction(click))
    assert REFUSED in click.out
    # Refused before the claim: an approver can still press the same button.
    assert pab.take(aid)


@pytest.mark.parametrize('action, user_id', [
    ('go', 42), ('spool', 42), ('material', 42), ('pick', 7), ('drop', 7)])
def test_plate_buttons_still_reach_their_handler(tmp_path, monkeypatch, action, user_id):
    """An approver may press every plate button; pick and drop start nothing,
    so any allowed user may. The id is unknown, so the handler answers it as old."""
    on_interaction, _calls = _rig(tmp_path, monkeypatch)
    click = _click(f'{pab.PLATE_PREFIX}:{action}:missing0', user_id=user_id)
    asyncio.run(on_interaction(click))
    assert click.out and REFUSED not in click.out


def test_alert_resume_runs_for_an_approver(tmp_path, monkeypatch):
    on_interaction, calls = _rig(tmp_path, monkeypatch)
    aid = pab.record('paused', '')
    click = _click(f'pbalert:resume:{aid}', user_id=42)
    asyncio.run(on_interaction(click))
    assert [action for action, _alert in calls] == ['resume']
    assert ('followup', 'Done.') in click.out
