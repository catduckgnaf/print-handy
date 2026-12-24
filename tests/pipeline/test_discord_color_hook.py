import asyncio
import json
import threading
from types import SimpleNamespace as S
from unittest.mock import AsyncMock,patch
import pytest
from .test_discord_color_intake import Transport
from .test_color_intake import source,state
from print_handy.core import printer_state, source_colors
from print_handy.jobs import common as jobs_common


def load_plugin(name):
    from print_handy.bot.handlers import color_selection as mod
    # color_selection_dispatch lives on print_handy.bot.handlers.color_selection.
    assert hasattr(mod, 'color_selection_dispatch')
    assert name
    return mod

@pytest.mark.asyncio
async def test_profile_hook_uses_real_discord_and_persists(tmp_path):
    mod=load_plugin('candidate_feedback')
    p=source(tmp_path);jp=tmp_path/'job-a'/'JOB.json';jp.parent.mkdir()
    jp.write_text(json.dumps({'downloaded_file':str(p),'color_manifest':source_colors.inventory(p)}))
    adapter=Transport([0,0,0,1,0,1])  # first pick answers the new color mode question: preserve per stencil
    src=S(platform=S(value='discord'),user_id='42',chat_id='offline',thread_id=None)
    event=S(source=src,text='/print-colors job-a',internal=False)
    gateway=S(_is_user_authorized_for_source=lambda s:True,_delivery_adapter_for=lambda s:adapter)
    with patch.object(jobs_common,'ARCHIVE',tmp_path),patch.object(printer_state,'load',return_value=state()):
        result=await mod.color_selection_dispatch(event,gateway)
    assert result['action']=='skip'
    assert len(adapter.questions)==5, adapter.sent
    assert json.loads(jp.read_text())['color_decisions']['mode']=='per_part'
    assert len(adapter.sent)==1

@pytest.mark.asyncio
async def test_hook_unauthorized_has_zero_transport(tmp_path):
    mod=load_plugin('candidate_feedback_denied')
    adapter=S(send=AsyncMock(),send_clarify=AsyncMock())
    src=S(platform=S(value='discord'),user_id='intruder',chat_id='offline',thread_id=None)
    gateway=S(_is_user_authorized_for_source=lambda s:False,_delivery_adapter_for=lambda s:adapter)
    assert await mod.color_selection_dispatch(S(source=src,text='/print-colors /etc/JOB.json'),gateway) is None
    adapter.send.assert_not_called();adapter.send_clarify.assert_not_called()


def _command(tmp_path, adapter, text='/print-colors job-a'):
    src = S(platform=S(value='discord'), user_id='42', chat_id='offline', thread_id=None)
    gateway = S(_is_user_authorized_for_source=lambda s: True, _delivery_adapter_for=lambda s: adapter)
    return S(source=src, text=text, internal=False), gateway


def _archived_job(tmp_path):
    folder = tmp_path / 'job-a'
    folder.mkdir()
    p = source(tmp_path)
    jp = folder / 'JOB.json'
    jp.write_text(json.dumps({'downloaded_file': str(p), 'color_schema': 'part_slots_v1',
                              'color_manifest': source_colors.inventory(p)}))
    return jp


@pytest.mark.asyncio
async def test_job_lookup_and_printer_record_are_read_off_the_event_loop(tmp_path):
    mod = load_plugin('off_loop')
    jp = _archived_job(tmp_path)
    adapter = Transport([0])
    seen = []
    real = mod.resolve_job_ref

    def lookup(*args):
        seen.append(('lookup', threading.get_ident()))
        return real(*args)

    def load(**kwargs):
        seen.append(('load', threading.get_ident()))
        return state()

    with patch.object(jobs_common, 'ARCHIVE', tmp_path), patch.object(printer_state, 'load', load), \
            patch.object(mod, 'resolve_job_ref', lookup):
        await mod.color_selection_dispatch(*_command(tmp_path, adapter))
    assert [name for name, _ in seen] == ['lookup', 'load']
    assert [name for name, ident in seen if ident == threading.get_ident()] == []
    assert [row['slot'] for row in json.loads(jp.read_text())['color_decisions']['choices'].values()] == [1, 3]
    assert not [key for key in mod._seen if key[0] == 'color-ui']


@pytest.mark.asyncio
async def test_second_tap_during_the_job_lookup_starts_no_second_flow(tmp_path):
    mod = load_plugin('second_tap')
    _archived_job(tmp_path)
    adapter = Transport([0])
    looking, release = threading.Event(), threading.Event()
    real, lookups = mod.resolve_job_ref, []

    def lookup(*args):
        lookups.append(args[0])
        if len(lookups) == 1:
            looking.set()
            release.wait(5)
        return real(*args)

    with patch.object(jobs_common, 'ARCHIVE', tmp_path), patch.object(printer_state, 'load', lambda **kw: state()), \
            patch.object(mod, 'resolve_job_ref', lookup):
        first = asyncio.ensure_future(mod.color_selection_dispatch(*_command(tmp_path, adapter)))
        assert await asyncio.to_thread(looking.wait, 5)
        assert not first.done()
        second = await mod.color_selection_dispatch(*_command(tmp_path, adapter))
        assert second == {'action': 'skip', 'reason': 'color selection already active'}
        assert not adapter.questions
        # An unknown job is still answered while another command is active.
        missing = await mod.color_selection_dispatch(*_command(tmp_path, adapter, '/print-colors nope'))
        assert missing['reason'] == 'color selection job not found'
        release.set()
        assert (await first)['reason'] == 'deterministic color selection handled'
    assert len(adapter.questions) == 1 and len(adapter.sent) == 2
    assert not [key for key in mod._seen if key[0] == 'color-ui']


@pytest.mark.asyncio
async def test_a_command_from_during_a_flow_starts_none_when_its_lookup_ends_after_that_flow(tmp_path):
    mod = load_plugin('late_lookup')
    _archived_job(tmp_path)
    adapter = Transport([0])
    first_looking, first_release, second_looking, second_release = (threading.Event() for _ in range(4))
    real, lookups = mod.resolve_job_ref, []

    def lookup(*args):
        lookups.append(args[0])
        if len(lookups) <= 2:
            looking, release = ((first_looking, first_release), (second_looking, second_release))[len(lookups) - 1]
            looking.set()
            release.wait(5)
        return real(*args)

    with patch.object(jobs_common, 'ARCHIVE', tmp_path), patch.object(printer_state, 'load', lambda **kw: state()), \
            patch.object(mod, 'resolve_job_ref', lookup):
        first = asyncio.ensure_future(mod.color_selection_dispatch(*_command(tmp_path, adapter)))
        assert await asyncio.to_thread(first_looking.wait, 5)
        second = asyncio.ensure_future(mod.color_selection_dispatch(*_command(tmp_path, adapter)))
        assert await asyncio.to_thread(second_looking.wait, 5)
        first_release.set()
        assert (await first)['reason'] == 'deterministic color selection handled'
        asked, sent = len(adapter.questions), len(adapter.sent)
        second_release.set()
        assert await second == {'action': 'skip', 'reason': 'color selection already active'}
        assert (len(adapter.questions), len(adapter.sent)) == (asked, sent)
    assert not [key for key in mod._seen if key[0] == 'color-ui']
