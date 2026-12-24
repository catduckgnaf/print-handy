"""User-scoped conversational repairs on every chat transport (#1778).

An explicit /fix with a model upload, a repair request ("fix this") sent with
a model upload, or the "Work on this with AI" offer after a failed slice
starts a confined workspace. The same user's follow-up messages in the same
chat/thread operate on that workspace. Acceptance re-enters the existing
model intake, including normal slice and confirmation gates. No synthetic
acceptance bypasses those gates.

Everything else falls through to the later handlers: a question about a
defect, a request about the printer, and a plain "fix this" about the
channel's current job (the #978 chat repair in edit_chat) are not claimed.
Every model call passes the [ai] allowlist and hourly limit first
(``ai_fix.lane_allowed``).
"""
import asyncio
import json
import logging
import shutil
import tempfile
from pathlib import Path
from types import SimpleNamespace

from .common import _adapter_for, _is_print_discord_event, _confirm, _pkw, _routed_printer_id
from .. import fix_session
from ... import ai_routes, settings
from ...core import owned_worker

logger = logging.getLogger(__name__)

# Marks the intake the acceptance re-enters with the repaired copy, so a
# failed slice there is reported to the open session instead of offering a
# second one (#1778 review).
REENTRY_FLAG = 'fix_session_reentry'


def _is_command(text):
    stripped = str(text or '').strip()
    return stripped == '/fix' or stripped.startswith('/fix ')


def _is_start(text):
    """/fix, the offer's label typed back, or a #978 repair request (#985 guards kept)."""
    stripped = str(text or '').strip()
    return (_is_command(stripped)
            or stripped == fix_session.WORK_WITH_AI_LABEL
            or fix_session.is_fix_instruction(stripped))


def _lane(source, *, record):
    """(allowed, reason) under the [ai] allowlist and hourly limit (#902).

    ``record`` is true only right before a model call, so an offer or a
    session start never spends one of the user's hourly calls.
    """
    from print_handy.core import ai_fix
    try:
        return ai_fix.lane_allowed(str(getattr(source, 'user_id', '') or ''), record=record)
    except Exception:  # noqa: BLE001 - a broken lane check refuses, never sends
        logger.exception('AI lane check failed for a repair session')
        return False, 'the AI access check failed'


def _parse_plan(answer):
    """The model's JSON plan, tolerating a fenced ```json block around it."""
    text = str(answer or '').strip()
    if text.startswith('```'):
        lines = text.splitlines()[1:]
        if lines and lines[-1].strip().startswith('```'):
            lines = lines[:-1]
        text = '\n'.join(lines).strip()
    return json.loads(text)


def _source_file(event):
    """The one STL or 3MF the message carries, or None for none or several."""
    from print_handy.core import prepared_intake
    choices = []
    for path in prepared_intake.model_files(event):
        candidate = Path(path)
        if candidate not in choices:
            choices.append(candidate)
    return choices[0] if len(choices) == 1 and choices[0].is_file() else None


def _new_session(event):
    """Copy an explicitly supplied model into a private job workspace."""
    source = event.source
    selected = _source_file(event)
    if selected is None:
        return None
    if selected.suffix.lower() not in ('.stl', '.3mf'):
        return None
    from print_handy.core.intake_resources import check_source
    check_source(selected)
    root = Path(settings.current()['paths']['cache']) / 'fix-sessions'
    root.mkdir(parents=True, exist_ok=True)
    workspace = Path(tempfile.mkdtemp(prefix='ph-fix-', dir=root))
    try:
        target = workspace / 'source' / selected.name
        target.parent.mkdir()
        shutil.copyfile(selected, target)
        job_path = workspace / 'JOB.json'
        job_path.write_text(json.dumps({
            'downloaded_file': str(target.resolve()),
            'selected_source': {'type': 'upload', 'path': str(target.resolve())},
        }), encoding='utf-8')
        return fix_session.start_session(
            str(source.user_id), str(source.chat_id),
            getattr(source, 'thread_id', None), job_path, target)
    except BaseException:
        shutil.rmtree(workspace, ignore_errors=True)
        raise


def _probe_slicer(printer_id):
    """``slicer(path)`` for the session's ``slice_probe``: one slice with the printer's current profile.

    It slices into a scratch folder inside the session workspace and removes
    it again; only the warnings, time and grams are kept (#1777). The
    printer is the one this chat routes to, the same one ``accept`` hands
    the repaired copy to.
    """
    def slicer(path):
        from print_handy.core import cost_parse, printer_state
        from print_handy.core.orca_adapter import slice_model
        from print_handy.jobs.store import _job_adapter
        from print_handy.skills.print_repair.tools import ToolError, probe_result
        from print_handy.webui.convert import public_detail
        path = Path(path)
        folder = Path(tempfile.mkdtemp(prefix='probe-', dir=path.parent))
        try:
            state = printer_state.load(**_pkw(printer_id))
            adapter = _job_adapter({'printer_id': printer_id} if printer_id else {})
            output, meta, _configs = slice_model(path, folder / 'sliced', state, adapter=adapter)
            usage = cost_parse.usage_from_file(output) if output else None
            return probe_result(meta, usage)
        except ToolError:
            raise
        except Exception as exc:
            logger.info('slice probe failed for a repair session: %r', exc)
            detail = public_detail(exc)
            raise ToolError('the slicer could not slice this file'
                            + (f': {detail}' if detail else '')) from None
        finally:
            shutil.rmtree(folder, ignore_errors=True)
    return slicer


def _attach_slicer(session, source, gateway):
    """Let the session's repair tools slice, on the printer this chat routes to."""
    skill = getattr(session, 'skill_session', None)
    if skill is not None and getattr(skill, 'slicer', None) is None:
        skill.slicer = _probe_slicer(_routed_printer_id(source, gateway))


def _complete(session, message, tools):
    """Ask the configured heavy tier for an exact JSON tool plan.

    ai_routes is Print Handy's sole model transport; its current interface
    returns text, so tool calls are parsed and verified locally by Session.
    """
    from print_handy.skills import print_repair
    relative = session.current_file.relative_to(session.skill_session.workspace).as_posix()
    prompt = (print_repair.load().system_prompt()
              + '\nReturn ONLY a JSON object with keys "content" (string) and '
                '"tool_calls" (array of {"name": string, "arguments": object}). '
                'Call only the listed tools. Do not claim changes unless a tool '
                'succeeds. Never start a print. When you call only diagnosis tools, '
                'Print Handy sends their results back and asks you again: use the '
                'measured Z, areas and regions for any repair, and say in "content" '
                'what the scans found.\n'
              + 'Allowed tools: ' + json.dumps(tools) + '\n'
              + 'Current mesh path: ' + json.dumps(relative))
    messages = [{'role': 'system', 'content': prompt}]
    # process_turn has already recorded this message as the newest history
    # item; it is sent once, as the final user message below.
    past = list(session.history)
    if past and past[-1].get('role') == 'user' and past[-1].get('content') == message:
        past.pop()
    for item in past[-12:]:
        if item.get('role') in ('user', 'assistant'):
            messages.append({'role': item['role'], 'content': str(item.get('content') or '')[:3000]})
        elif item.get('role') == 'tool':
            # Scan results from an earlier turn, measured by Print Handy.
            messages.append({'role': 'user', 'content': 'Earlier tool results from Print Handy: '
                             + str(item.get('content') or '')[:3000]})
    messages.append({'role': 'user', 'content': message})
    # This turn's earlier rounds: the plan the model returned, then what its
    # diagnosis calls measured (#1777).
    for plan, results in getattr(session, 'rounds', None) or []:
        messages.append({'role': 'assistant', 'content': plan})
        messages.append({'role': 'user', 'content': 'Tool results from Print Handy: ' + results
                         + '\nPlan the next step from these results. Current mesh path: '
                         + json.dumps(session.current_file.relative_to(
                             session.skill_session.workspace).as_posix())})
    answer, _served_by = ai_routes.call('heavy', messages, max_tokens=900)
    return _parse_plan(answer)


async def _send(adapter, source, text):
    return await adapter.send(chat_id=source.chat_id, content=text,
                              metadata={'thread_id': source.thread_id}
                              if getattr(source, 'thread_id', None) else None)


async def _accept(event, gateway, adapter, session):
    """Verified normal intake BEFORE committing accepted/repointed state.

    The session lock is held from here until the job is repointed, so a repair
    turn cannot change current_file between intake and acceptance.
    """
    source = event.source
    if not session.lock.acquire(blocking=False):
        await _send(adapter, source, 'A repair step is still running. Type accept again '
                    'when it finishes. Nothing was accepted.')
        return {'action': 'skip', 'reason': 'repair step still running'}
    try:
        return await _accept_locked(event, gateway, adapter, session)
    finally:
        session.lock.release()


async def _checked_off_loop(check_source, path):
    """Run the whole-model check in a thread; returns a check that repeats its verdict at once.

    Only the reading leaves the loop. process_turn still decides and writes the
    job there in one step, so a session that ended meanwhile is not accepted.
    """
    failure = None
    try:
        await owned_worker.in_thread(check_source, path)
    except Exception as exc:
        failure = exc

    def verdict(_path):
        if failure is not None:
            raise failure
    return verdict


async def _accept_locked(event, gateway, adapter, session):
    source = event.source
    if not session.active():
        await _send(adapter, source, 'This repair session already ended. Nothing was changed.')
        return {'action': 'skip', 'reason': 'repair session ended'}
    if fix_session._same_path(session.current_file, session.original_file):
        await _send(adapter, source, 'There is no repaired copy to accept. The original is unchanged.')
        return {'action': 'skip', 'reason': 'no repaired file to accept'}
    from print_handy.core.intake_resources import check_source
    try:
        await asyncio.to_thread(check_source, session.current_file)
        model_link_dispatch = globals().get('model_link_dispatch')
        if model_link_dispatch is None:
            from print_handy.bot.handlers.model_link import model_link_dispatch
        synthetic = SimpleNamespace(
            source=source, text='', media_urls=[str(session.current_file)],
            internal=False, message_id=f'fix-intake-{session.started_at}',
            metadata={REENTRY_FLAG: True})
        result = await model_link_dispatch(synthetic, gateway)
        reason = result.get('reason') if isinstance(result, dict) else None
        if reason not in ('sliced and start handled by button flow',
                          'operator did not start the sliced plate'):
            await _send(adapter, source, 'Normal intake did not finish verifying the repaired file. '
                        'The fix session stays open; nothing was accepted.')
            return {'action': 'skip', 'reason': 'repair intake incomplete'}
        check = await _checked_off_loop(check_source, session.current_file)
        output = fix_session.process_turn(
            session, 'accept', ai_complete=lambda *_: None,
            resume_intake=lambda _session: True, locked=True, check=check)
    except Exception:
        logger.exception('normal intake failed during fix acceptance')
        await _send(adapter, source, 'Normal intake failed. The repair was not accepted; '
                    'the original job is unchanged.')
        return {'action': 'skip', 'reason': 'repair intake failed'}
    await _send(adapter, source, output['reply'])
    return {'action': 'skip', 'reason': 'repair accepted' if output['accepted']
            else 'repair acceptance refused'}


async def offer_failed_intake(event, gateway, adapter):
    """Offer a scoped, explicit repair action after a failed uploaded-model slice.

    Only the requesting user's uploaded file is eligible: a recent unrelated
    archived job is never treated as the source of a repair. This uses the
    same adapter confirmation UI on Discord, Telegram, Matrix and Web chat.
    """
    if (getattr(event, 'metadata', None) or {}).get(REENTRY_FLAG):
        # The acceptance's own re-entered intake: its failure is reported to
        # the open session, never answered with a second session.
        return None
    if not ai_routes.ready('heavy') or _source_file(event) is None:
        return None
    source = event.source
    allowed, _why = _lane(source, record=False)
    if not allowed:
        return None
    metadata = {'thread_id': source.thread_id} if getattr(source, 'thread_id', None) else None
    live_key = (gateway._session_key_for_source(source)
                if hasattr(gateway, '_session_key_for_source') else None)
    choice = await _confirm(
        adapter, source, metadata, 'fix-problem-file',
        'That model could not be sliced. Work on a repaired copy with AI?',
        [fix_session.WORK_WITH_AI_LABEL, 'Not now'], 600,
        **({'live_key': live_key} if live_key is not None else {}))
    if choice != fix_session.WORK_WITH_AI_LABEL:
        return None
    try:
        session = await asyncio.to_thread(_new_session, event)
    except Exception:
        logger.exception('cannot start repair for rejected intake model')
        session = None
    if session is None:
        await _send(adapter, source, 'The original upload is no longer available. '
                    'Reattach the STL or 3MF with /fix to start a repair. Nothing changed.')
        return {'action': 'skip', 'reason': 'repair original unavailable'}
    _attach_slicer(session, source, gateway)
    await _send(adapter, source, fix_session.SESSION_START
                + ' Describe what needs fixing; accept or cancel when ready.')
    return {'action': 'skip', 'reason': 'repair session started after slice refusal'}


async def fix_dispatch(event, gateway, **_kwargs):
    if not _is_print_discord_event(event):
        return None
    source = event.source
    if not getattr(source, 'user_id', None) or not gateway._is_user_authorized_for_source(source):
        return None
    text = str(getattr(event, 'text', '') or '').strip()
    session = fix_session.get_session(str(source.user_id), str(source.chat_id),
                                      getattr(source, 'thread_id', None))
    if session is None:
        notice = fix_session.take_timeout_notice(
            str(source.user_id), str(source.chat_id), getattr(source, 'thread_id', None))
        if notice:
            adapter = _adapter_for(gateway, source)
            if adapter is not None:
                await _send(adapter, source, notice)
            # An explicit /fix still opens a fresh session after the notice, and
            # other slash commands fall through to their handlers. Ordinary text
            # stops here so the expired session cannot swallow it.
            if not _is_command(text):
                if text.startswith('/'):
                    return None
                return {'action': 'skip', 'reason': 'repair session timed out'}
        return await _maybe_start(event, gateway, source, text)
    # Commands for other features and unrelated new model uploads are always
    # left to their existing handlers, even while this conversation is open.
    if text.startswith('/') and not _is_command(text):
        return None
    if not _is_start(text) and _source_file(event) is not None:
        return None
    adapter = _adapter_for(gateway, source)
    if adapter is None:
        return None
    low = text.lower()
    if low in fix_session._ACCEPT:
        return await _accept(event, gateway, adapter, session)
    # Never wait on the session lock from a worker thread: the acceptance holds
    # it across a whole intake, and the default executor is shared with intake.
    if session.lock.locked():
        await _send(adapter, source, fix_session.BUSY_REPLY)
        return {'action': 'skip', 'reason': 'repair step still running'}
    if low in fix_session._CANCEL:
        output = await asyncio.to_thread(
            fix_session.process_turn, session, text, ai_complete=lambda *_: None)
    elif text == '/fix':
        await _send(adapter, source, 'A repair session is open. Describe the change, '
                    'or type accept or cancel.')
        return {'action': 'skip', 'reason': 'repair session status'}
    else:
        return await _turn(adapter, source, session, text)
    await _send(adapter, source, output['reply'])
    if output.get('busy'):
        return {'action': 'skip', 'reason': 'repair step still running'}
    return {'action': 'skip', 'reason': 'repair session handled'}


async def _maybe_start(event, gateway, source, text):
    """Start a session on /fix, or on a repair request sent with one model file.

    Anything else returns None so the later handlers run: with no model
    attached a "fix this" is the #978 chat repair of the channel's current
    job, and with the AI not ready only /fix answers (to say so).
    """
    if not _is_command(text):
        if not _is_start(text) or not ai_routes.ready('heavy') or _source_file(event) is None:
            return None
    adapter = _adapter_for(gateway, source)
    if adapter is None:
        return None
    if not ai_routes.ready('heavy'):
        await _send(adapter, source, 'The repair AI is not configured. Nothing was changed.')
        return {'action': 'skip', 'reason': 'repair AI unavailable'}
    allowed, why = _lane(source, record=False)
    if not allowed:
        await _send(adapter, source, f'No AI repair session was started ({why}). '
                    'Nothing was changed.')
        return {'action': 'skip', 'reason': 'repair: ' + why}
    try:
        session = await asyncio.to_thread(_new_session, event)
    except Exception:
        logger.exception('repair intake source could not be prepared')
        await _send(adapter, source, 'That file could not be prepared for repair. '
                    'Nothing was changed or printed.')
        return {'action': 'skip', 'reason': 'repair setup failed'}
    if session is None:
        await _send(adapter, source, 'Attach one STL or 3MF file with /fix to start '
                    'a private repair session.')
        return {'action': 'skip', 'reason': 'repair needs a model'}
    _attach_slicer(session, source, gateway)
    await _send(adapter, source, fix_session.SESSION_START
                + ' Describe the repair, then type accept or cancel.')
    # The request that started the session ("fix this", "/fix sink it 1 mm")
    # is its first turn, not dropped (#1778 review).
    instruction = text[len('/fix'):].strip() if _is_command(text) else text
    if instruction == fix_session.WORK_WITH_AI_LABEL:
        instruction = ''
    if instruction:
        await _turn(adapter, source, session, instruction)
    return {'action': 'skip', 'reason': 'repair session started'}


async def _turn(adapter, source, session, text):
    """One model turn under the [ai] allowlist and hourly limit; the reply is posted."""
    allowed, why = _lane(source, record=True)
    if not allowed:
        await _send(adapter, source, f'No AI repair step was requested ({why}). '
                    'Nothing was changed.')
        return {'action': 'skip', 'reason': 'repair: ' + why}
    output = await asyncio.to_thread(
        fix_session.process_turn, session, text, ai_complete=_complete)
    await _send(adapter, source, output['reply'])
    if output.get('busy'):
        return {'action': 'skip', 'reason': 'repair step still running'}
    return {'action': 'skip', 'reason': 'repair session handled'}


# --- handler interface (#1323) ---
from ._gates import free_text

match = free_text
handle = fix_dispatch
