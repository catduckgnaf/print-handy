"""Chat model edits and model questions (#903).

The edit handler (``print_handy.bot.handlers.edit``) keeps a thin
``edit_dispatch`` that passes the shared handler helpers as the host, so
this module reuses their gate, confirm, state and design helpers without
importing the handler package.
"""
import asyncio
import contextvars
import copy
import json
import logging
import re
import time
from pathlib import Path

from print_handy.core import owned_worker
from print_handy.runtime import _config

logger = logging.getLogger(__name__)

_HOST = contextvars.ContextVar('print_handy_edit_chat_host')


def _h():
    """The plugin namespace that started the current dispatch."""
    return _HOST.get()


async def edit_dispatch(event, gateway, *, host, **kwargs):
    """Entry point: bind the plugin host for this dispatch, then run it."""
    token = _HOST.set(host)
    try:
        return await _dispatch(event, gateway, **kwargs)
    finally:
        _HOST.reset(token)


async def follow_up(event, gateway, source, adapter, instruction, *, host):
    """Apply an edit or answer a question carried in the same message as a
    model link or file, after the intake prepared the new job (#903)."""
    token = _HOST.set(host)
    try:
        return await _follow_up(event, gateway, source, adapter, instruction)
    finally:
        _HOST.reset(token)


# ------------------------------------------------------------------ chat model edits (#903)
#
# One verified edit-plan pipeline: a chat edit request resolves through
# the deterministic vocabulary in core/edit_plan.py (fuzzy, confirm
# first — never an action on a guess), or, when the vocabulary cannot
# resolve it, the AI lane proposes a plan from the same vocabulary (or a
# geometry route into the design engine). The plan is probe-sliced and
# verified BEFORE the job is touched; only a verified edit re-enters the
# intake flow, which re-slices and re-asks every approval against the
# new G-code hash. Authorization follows the channel's normal access;
# the AI lane is further gated by ai.allowed_users and the per-user
# hourly limit (#902, rescoped). A denied AI lane still leaves the
# vocabulary working.

_EDIT_UNDO_RE = re.compile(
    r"^\s*(undo|undo (the )?last edit|take back (the )?last edit|revert (the )?last edit)\s*[.!]?\s*$",
    re.IGNORECASE)


def _edit_current_job(root, source):
    """(receipt, job_path, job) for the newest live intake in this
    channel/thread, or None. The job the user last prepared here is the
    job an edit applies to."""
    best = None
    for path in Path(root).glob('*.json'):
        try:
            receipt = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        if str(receipt.get('chat_id')) != str(source.chat_id):
            continue
        receipt_thread = receipt.get('thread_id')
        source_thread = getattr(source, 'thread_id', None)
        if (str(receipt_thread) if receipt_thread else None) != \
                (str(source_thread) if source_thread else None):
            continue
        if receipt.get('status') in ('CANCELLED', 'CANCELLED_OVERSIZED', 'EXPIRED',
                                     'DECLINED_REPRINT', 'DECLINED_FOLLOWUP', 'INTERRUPTED',
                                     'EDITED'):
            continue
        job_json = receipt.get('job_json')
        if not job_json or not Path(job_json).is_file():
            continue
        when = path.stat().st_mtime
        if best is None or when > best[0]:
            best = (when, receipt, Path(job_json))
    if best is None:
        return None
    try:
        job = json.loads(best[2].read_text())
    except (OSError, ValueError):
        return None
    return best[1], best[2], job


def _edit_is_multipart(job):
    audit = job.get('audit') or {}
    decisions = job.get('color_decisions') or {}
    return int(audit.get('parts') or 1) > 1 or decisions.get('mode') == 'per_part'


def _edit_probe(job, plan):
    """Slice a throwaway copy of the job with the plan applied and verify
    the result. Returns (ok, lines). The real job is never touched."""
    import shutil
    import tempfile
    from print_handy.core import edit_plan
    from ..jobs import slice as jobs_slice
    from ..jobs import store as jobs_store
    scratch = Path(tempfile.mkdtemp(prefix='print-handy-edit-probe-'))
    try:
        probe_dir = scratch / 'job'
        probe_dir.mkdir()
        probe = copy.deepcopy(job)
        source = Path(job.get('downloaded_file') or '')
        if not source.is_file():
            return False, ['FAILED: the model file for this job is no longer on disk']
        local = probe_dir / source.name
        shutil.copyfile(source, local)
        probe['downloaded_file'] = str(local)
        if probe.get('sources'):
            probe['sources'] = [dict(probe['sources'][0], path=str(local), name=source.name)]
        edit_plan.apply_plan(probe, plan)
        if plan.get('kind') == 'copies':
            # Probe only: label objects so the copy count is measurable on
            # profiles that ship with labels off (Codex P2 on #908).
            probe['edit_settings'] = dict(probe.get('edit_settings') or {}, label_objects=True)
        probe_path = probe_dir / 'JOB.json'
        jobs_store.write_job(probe_dir, probe)
        try:
            outputs = jobs_slice.slice_job(str(probe_path))
        except Exception as exc:
            return False, [f'FAILED: the edited slice did not run: {exc}']
        if not outputs:
            return False, ['FAILED: the edited slice produced no G-code']
        text = Path(outputs[0]).read_text(errors='ignore')
        return edit_plan.verify_slice(plan, gcode_text=text,
                                      before_dims=edit_plan.job_dims(job))
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


def _build_volume(job, source, gateway):
    """[x, y, z] mm for the job's printer: its saved state, else settings.
    Settings keep bed_mm as two values and the height separately, so the
    height is added here; a fit answer must check it (Codex P2 on #908)."""
    from print_handy import settings
    printer = settings.current().get('printer') or {}
    bed = list(printer.get('bed_mm') or [])[:2]
    height = printer.get('max_print_height_mm')
    try:
        from print_handy.core import printer_state
        pid = job.get('printer_id') or _h()._routed_printer_id(source, gateway)
        state = printer_state.load(**_h()._pkw(pid))
        bed = list(state.get('bed_mm') or bed)[:2]
        height = state.get('max_print_height_mm') or height
    except Exception:
        logger.debug("optional printer dimension lookup failed", exc_info=True)
    return bed + ([height] if height else [])


async def _edit_question(event, gateway, source, adapter, kind):
    """Answer a question about the current job (#903) from its slice result and
    mesh; a supports question on an unsupported slice offers the #904 choice."""
    from print_handy.core import model_questions, owned_worker
    from ..jobs import store as jobs_store
    from ..intake.support_flow import PRINT_NO_SUPPORTS_LABEL, RESLICE_SUPPORTS_LABEL
    metadata = {'thread_id': source.thread_id} if source.thread_id else None

    async def say(content):
        await adapter.send(chat_id=source.chat_id, metadata=metadata, content=content)

    found = _edit_current_job(_h()._state_dir() / 'model-link-intakes', source)
    if found is None:
        return None  # no job here: the question is not about a model, leave it to chat
    _receipt, job_path, job = found
    if kind == 'size':
        await say(model_questions.size_answer(job))
        return {'action': 'skip', 'reason': 'question answered: size'}
    if kind == 'fit':
        await say(model_questions.fit_answer(job, _build_volume(job, source, gateway)))
        return {'action': 'skip', 'reason': 'question answered: fit'}
    model = job.get('downloaded_file')
    # Off the event loop: both mesh checks read the whole model, seconds on a large one.
    answer, offer = await owned_worker.in_thread(
        model_questions.supports_answer, job, model if model and Path(model).is_file() else None)
    if not offer:
        await say(answer)
        return {'action': 'skip', 'reason': 'question answered: supports'}
    timeout = _config.question_timeout_s()
    # A safety choice: approval users only, like the intake's own prompt (Codex P2 on #908).
    pick = await _h()._confirm(adapter, source, metadata, 'model-question', answer + '\nWhat should I do?',
                          [RESLICE_SUPPORTS_LABEL, PRINT_NO_SUPPORTS_LABEL], timeout,
                          live_key=gateway._session_key_for_source(source), approval=True)
    if pick == RESLICE_SUPPORTS_LABEL:
        jobs_store.record_support_decision(job_path.parent, True)
        job = json.loads(job_path.read_text())
        await say('Re-slicing with supports.')
        await _edit_reenter(event, gateway, source, adapter, job)
        return {'action': 'skip', 'reason': 'question answered: re-slice with supports'}
    if pick == PRINT_NO_SUPPORTS_LABEL:
        jobs_store.record_support_decision(job_path.parent, False)
        await say('Recorded: print without supports. The slice is unchanged.')
        return {'action': 'skip', 'reason': 'question answered: print without supports'}
    await say('No change made.')
    return {'action': 'skip', 'reason': 'question answered: no choice'}


async def _edit_reenter(event, gateway, source, adapter, job):
    """Re-enter the intake flow with the edited job as a resume: the flow
    re-slices it, shows the new summary and preview, and asks every
    approval fresh against the new G-code hash."""
    from print_handy.core import printer_state
    from print_handy.core.prepared_intake import carry_decisions, prepare_link, resume_job
    resume = carry_decisions(resume_job(job), job)
    root = _h()._state_dir() / 'model-link-intakes'
    pid = job.get('printer_id') or _h()._routed_printer_id(source, gateway)
    return await prepare_link(event, adapter, printer_state.load(**_h()._pkw(pid)), root,
                              reuse=resume, **_h()._pkw(pid))


def _edit_new_job(root, source, event):
    """The job record the re-entered intake just wrote for this event."""
    from ..jobs import store as jobs_store
    try:
        iid = jobs_store.intake_id_from_message(source, getattr(event, 'message_id', None))
        receipt = json.loads((Path(root) / (iid + '.json')).read_text())
        job_path = Path(receipt['job_json'])
        return job_path, json.loads(job_path.read_text())
    except Exception:
        return None, None


async def _edit_finish_record(root, source, event, *, verification):
    """Complete the provenance record on the NEW job (the resume carried
    it over) with the verification result and the new G-code's hash."""
    from print_handy.core import edit_plan
    from ..jobs import store as jobs_store
    job_path, new_job = _edit_new_job(root, source, event)
    if new_job is None:
        return
    gcode = new_job.get('gcode')
    edit_plan.finish_edit_record(
        new_job, verification=verification,
        output_sha256=edit_plan.file_sha256(gcode) if gcode else None)
    jobs_store.write_job(job_path.parent, new_job)


async def _edit_apply(event, gateway, source, adapter, job_path, job, plan, *, lane):
    """Probe-verify, record, apply and re-enter one confirmed plan."""
    from print_handy.core import edit_plan
    from ..jobs import store as jobs_store
    metadata = {'thread_id': source.thread_id} if source.thread_id else None

    async def say(content):
        await adapter.send(chat_id=source.chat_id, metadata=metadata, content=content)

    ok, lines = await asyncio.to_thread(_edit_probe, job, plan)
    if not ok:
        await say('That edit did not verify, so nothing was changed:\n'
                  + '\n'.join(f'- {line}' for line in lines))
        return {'action': 'skip', 'reason': 'edit verification failed'}
    actor = f"{_h()._platform_value(source) or 'discord'}:{getattr(source, 'user_id', '')}"
    source_path = job.get('downloaded_file')
    original = copy.deepcopy(job)  # restored verbatim if re-entry fails
    record = edit_plan.record_edit(job, plan, actor=actor, lane=lane,
                                   source_sha256=edit_plan.file_sha256(source_path))
    edit_plan.apply_plan(job, plan)
    jobs_store.write_job(job_path.parent, job)
    try:
        result = await _edit_reenter(event, gateway, source, adapter, job)
    except Exception as exc:
        # The message below says the job is unchanged, so make that
        # true: write the pristine record back over the applied edit
        # (whose provenance record goes with it — the attempt is in
        # the log, and a failed edit must not steer later edits/undo).
        jobs_store.write_job(job_path.parent, original)
        logger.warning('edit re-entry failed after a verified probe slice: %r', exc)
        await say('The edit verified on a test slice, but re-slicing the job for presentation '
                  'failed, so the job above is unchanged. Nothing was started.')
        return {'action': 'skip', 'reason': 'edit re-entry failed'}
    await _edit_finish_record(_h()._state_dir() / 'model-link-intakes', source, event,
                              verification=lines)
    await say('Edit applied and verified:\n' + '\n'.join(f'- {line}' for line in lines))
    return result if isinstance(result, dict) else {'action': 'skip', 'reason': 'edit applied'}


async def _edit_undo(event, gateway, source, adapter, job_path, job):
    from print_handy.core import edit_plan
    from ..jobs import store as jobs_store
    metadata = {'thread_id': source.thread_id} if source.thread_id else None

    async def say(content):
        await adapter.send(chat_id=source.chat_id, metadata=metadata, content=content)

    actor = f"{_h()._platform_value(source) or 'discord'}:{getattr(source, 'user_id', '')}"
    # An AI fix (#978) is undone as one step -- its file swap and all of its
    # plans -- when it is the newest change on the job.
    from print_handy.core import ai_fix
    fix = ai_fix.undo_last_fix(job, actor=actor)
    if fix is not None:
        jobs_store.write_job(job_path.parent, job)
        result = await _edit_reenter(event, gateway, source, adapter, job)
        await _edit_finish_record(_h()._state_dir() / 'model-link-intakes', source, event,
                                  verification=['undo: the AI fix was reverted and the original '
                                                'state re-sliced by the intake flow'])
        changes = '; '.join(fix.get('changes') or []) or 'the AI fix'
        await say(f'Undid the AI fix ({changes}). The job points at the original file again and '
                  'was re-sliced above; approvals are asked again for the new G-code.')
        return result if isinstance(result, dict) else {'action': 'skip', 'reason': 'fix undone'}
    if not (job.get('edits')):
        await say('There is no edit to undo on the current job.')
        return {'action': 'skip', 'reason': 'nothing to undo'}
    undone = edit_plan.undo_last_edit(job, actor=actor)
    if undone is None:
        await say('Every edit on the current job has already been undone.')
        return {'action': 'skip', 'reason': 'nothing to undo'}
    jobs_store.write_job(job_path.parent, job)
    result = await _edit_reenter(event, gateway, source, adapter, job)
    await _edit_finish_record(_h()._state_dir() / 'model-link-intakes', source, event,
                              verification=['undo: the restored state was re-sliced by the '
                                            'intake flow'])
    await say(f"Undid the last edit ({edit_plan.describe_plan(undone['plan'])}). "
              'The restored job was re-sliced above; approvals are asked again for the new G-code.')
    return result if isinstance(result, dict) else {'action': 'skip', 'reason': 'edit undone'}


_EDIT_AI_CALLS = {}
_MENTION_RE = re.compile(r'<(?:@[!&]?|#)\d+>|@(?:everyone|here)\b')


def _sanitize_mentions(text):
    """Strip Discord user, role and channel mentions and @everyone/@here (#902)."""
    return re.sub(r'\s{2,}', ' ', _MENTION_RE.sub('', str(text or ''))).strip()


def _edit_ai_allowed(source, now=None):
    """(allowed, reason) for the AI edit lane: the [ai] allowed_users list and the
    per-user edit_requests_per_hour limit (#902). A refused request falls back to
    the vocabulary; nothing is sent to the endpoint."""
    from print_handy.core import edit_plan
    try:
        from print_handy import settings
        ai = settings.current().get('ai') or {}
    except Exception:
        ai = {}
    return edit_plan.ai_lane_allowed(getattr(source, 'user_id', ''), ai, _EDIT_AI_CALLS,
                                     time.time() if now is None else now)


# Short per-user, per-channel memory for the AI edit lane (#902, rescoped):
# the last few exchanges, so "make it stronger" can follow "thicker walls?".
MEMORY_TURNS = 3
MEMORY_TTL_S = 30 * 60
_EDIT_MEMORY = {}


def _memory_key(source):
    return (str(getattr(source, 'chat_id', '')), getattr(source, 'thread_id', None) or None,
            str(getattr(source, 'user_id', '')))


def _recall(key, now=None):
    now = time.time() if now is None else now
    turns = [t for t in _EDIT_MEMORY.get(key, []) if now - t[0] <= MEMORY_TTL_S]
    if turns:
        _EDIT_MEMORY[key] = turns
    else:
        _EDIT_MEMORY.pop(key, None)
    return turns


def _remember(key, prompt, reply, now=None):
    now = time.time() if now is None else now
    turns = _recall(key, now) + [(now, str(prompt), str(reply))]
    _EDIT_MEMORY[key] = turns[-MEMORY_TURNS:]


async def _edit_ai_reply(cfg, source, prompt):
    """One AI-lane answer for an edit request through the configured
    design/LLM HTTP endpoint. Returns the reply text, or None when no
    endpoint resolves or the user may not use the AI lane."""
    from print_handy.core import design
    if design.resolve_http_config(cfg) is None:
        return None
    allowed, reason = _edit_ai_allowed(source)
    if not allowed:
        logger.info('edit AI lane refused for %s: %s', getattr(source, 'user_id', '?'), reason)
        return None
    key = _memory_key(source)
    messages = []
    for _, said, answered in _recall(key):
        messages += [{'role': 'user', 'content': said}, {'role': 'assistant', 'content': answered}]
    messages.append({'role': 'user', 'content': prompt})
    reply = await asyncio.to_thread(design.http_complete, cfg, messages)
    if reply:
        _remember(key, prompt, reply)
    return reply


async def _edit_geometry_route(event, gateway, source, adapter, job, instruction):
    """Route a geometry change into the design engine (#388) — refused
    up front for a multi-part 3MF, whose per-part assignments a mesh
    edit would silently flatten.

    From the first turn on this is a design conversation, run by the same
    plugin helpers /print-design uses (#1206): the owner's design claim is
    held for the whole route (P2-151), the turn is acknowledged, the reply
    shows any check finding that survived, a typed answer at the question
    is a button word or the next change, and an unexpected failure is
    reported honestly and still releases the claim.
    """
    from print_handy.core import design, edit_plan, geometry_layout, orca_adapter
    host = _h()
    metadata = {'thread_id': source.thread_id} if source.thread_id else None

    async def say(content):
        await adapter.send(chat_id=source.chat_id, metadata=metadata, content=content)

    owner = host._design_owner(source)
    if owner in host._DESIGN_BUSY:
        return await host._design_busy_reply(adapter, source)
    if _edit_is_multipart(job):
        await say('That change edits the model geometry itself, and this is a multi-part '
                  'model: a geometry edit would flatten it to a single-color mesh and lose '
                  'the per-part color assignments, so I will not do it silently. Job edits '
                  '(supports, scale, rotation, copies, brim, layer height, infill) keep every '
                  'assignment — or split the model and edit one part at a time.')
        return {'action': 'skip', 'reason': 'geometry edit refused for multi-part model'}
    source_path = Path(job.get('downloaded_file') or '')
    if not source_path.is_file():
        await say('The model file for this job is no longer on disk, so I cannot edit its geometry.')
        return {'action': 'skip', 'reason': 'geometry edit: source file missing'}
    cfg = _config.cfg()
    complete, _kind = host._design_transport(cfg)
    if complete is None:
        await say('That change needs the design model, and no design endpoint is configured '
                  '— see docs/DESIGN.md. Nothing was changed.')
        return {'action': 'skip', 'reason': 'geometry edit: no design endpoint'}

    # Both run off the event loop: they read and measure the whole mesh, seconds on a large model.
    def measure_source():
        return geometry_layout.describe_triangles(orca_adapter.source_triangles(source_path))

    def check_edited(stl_path):
        triangles = orca_adapter.read_stl_triangles(stl_path)
        facts = design.validate_stl(stl_path, triangles=triangles)
        if not edit_plan.finite_triangles(triangles):
            raise design.DesignError('the edited mesh has non-finite coordinates, '
                                     'so there is nothing safe to print')
        return facts

    with host._design_claim(owner):
        engine = host._design_engine(cfg, complete)
        try:
            before = await owned_worker.in_thread(measure_source)
            session = await asyncio.to_thread(engine.start_edit_session, owner, source.chat_id,
                                              instruction, source_path)
            result = await host._run_design_turn(engine, session, instruction, adapter, source,
                                                 metadata)
            after = await owned_worker.in_thread(check_edited, result['stl_path'])
        except Exception as exc:
            await say(host._design_failure_text(exc))
            return {'action': 'skip', 'reason': 'geometry edit failed'}
        note = ''
        if before.get('dimensions_mm') and after.get('dimensions_mm'):
            fmt = lambda dims: ' x '.join(f'{float(v):g}' for v in dims)
            note = (f"Geometry check: watertight, fits are re-checked by the intake; size "
                    f"{fmt(before['dimensions_mm'])} mm → {fmt(after['dimensions_mm'])} mm, "
                    f"volume {float(before.get('abs_volume_mm3') or 0):,.0f} → "
                    f"{float(after.get('abs_volume_mm3') or 0):,.0f} mm³.")
        return await host._design_conversation(event, gateway, adapter, engine, result,
                                               note=note)


def instruction_after_model(text, url=None):
    """The edit or question carried beside a model link or file in one
    message ("<link> shrink this by 20%"), or None when the rest of the
    message is not one. Plain intake text ("print this") stays None."""
    rest = str(text or '')
    if url:
        rest = rest.replace(url, ' ')
    rest = re.sub(r'https?://\S+', ' ', rest).strip()
    if not rest:
        return None
    from print_handy.core import ai_fix, edit_plan, model_questions
    if ai_fix.looks_like_repair(rest):
        return rest  # "fix this" beside a file is the #978 repair flow
    if model_questions.classify(rest) is not None:
        return rest
    try:
        if edit_plan.resolve_request(rest) is not None:
            return rest
    except edit_plan.PlanError:
        return rest
    return rest if edit_plan.looks_like_edit(rest) else None


def before_start_hook(event, gateway, source, adapter, instruction, *, host):
    """An intake hook (prepare_link ``before_start``) that applies an edit
    carried beside a model link or file to the job the intake just
    prepared, before any slice is armed or a start is offered (#903).

    Returns the edit's result when the edit was applied (the edit re-entered
    the flow with the edited job, so the first intake ends), or None to let
    the intake continue unchanged (edit declined, unresolved or refused)."""
    async def hook(job_path, _job):
        before = _edit_count(job_path)
        result = await follow_up(event, gateway, source, adapter, instruction, host=host)
        if _edit_count(job_path) > before and isinstance(result, dict):
            return result
        return None
    return hook


def _edit_count(job_path):
    try:
        return len(json.loads(Path(job_path).read_text()).get('edits') or [])
    except (OSError, ValueError, AttributeError):
        return 0


async def _repair_flow(event, gateway, source, adapter):
    """AI repair of the channel's current job (#978): "fix this" / "repair
    this" / "make this printable".

    The heavy tier proposes the fix; every change is shown (with a render
    preview for geometry/mesh changes) and confirmed before anything is
    applied. The confirmation is NOT an approval question -- any authorized
    user may ask for a fix; starting the fixed print keeps the intake's own
    approver gate. Repairs write a copy of the source (the original file is
    never overwritten, and the swap is recorded in the job's ``ai_fixes``),
    then the job re-enters the intake, which re-slices and re-runs every
    post-slice gate on the fixed model.
    """
    from print_handy.core import ai_fix, edit_plan
    from ..intake import worker as intake_worker
    from ..jobs import filament as jobs_filament
    from ..jobs import store as jobs_store
    metadata = {'thread_id': source.thread_id} if source.thread_id else None

    async def say(content):
        await adapter.send(chat_id=source.chat_id, metadata=metadata, content=content)

    if not ai_fix.heavy_ready():
        await say(ai_fix.UNCONFIGURED_NOTE + ' Nothing was changed.')
        return {'action': 'skip', 'reason': 'repair: AI not configured'}
    root = _h()._state_dir() / 'model-link-intakes'
    found = _edit_current_job(root, source)
    if found is None:
        await say('There is no current model job in this channel to fix. Send a model link '
                  'or drop the file first, and I will prepare it.')
        return {'action': 'skip', 'reason': 'repair: no current job'}
    _receipt, job_path, job = found
    source_path = Path(job.get('downloaded_file') or '')
    if not source_path.is_file():
        await say('The model file for this job is no longer on disk, so I cannot fix it.')
        return {'action': 'skip', 'reason': 'repair: source file missing'}
    text = str(getattr(event, 'text', '') or '')
    _is_repair, rest = ai_fix.split_repair_request(text)
    # Same [ai] allowlist and per-user rate limit as the AI edit lane (#902):
    # the heavy tier is the most expensive endpoint, never unmetered.
    allowed, why = ai_fix.lane_allowed(getattr(source, 'user_id', ''))
    if not allowed:
        await say(f'No AI fix was requested ({why}), so nothing was changed.')
        return {'action': 'skip', 'reason': 'repair: ' + why}
    # One fix budget per job, shared with the intake's Fix buttons (#978 follow-up).
    if ai_fix.attempts_left(job) <= 0:
        await say(ai_fix.out_of_attempts_message())
        return {'action': 'skip', 'reason': 'repair: out of fix attempts'}
    actor = f"{_h()._platform_value(source) or 'discord'}:{getattr(source, 'user_id', '')}"
    ai_fix.note_attempt(job, actor=actor, surface='chat')
    jobs_store.write_job(job_path.parent, job)
    source_sha = edit_plan.file_sha256(source_path)
    mesh = await asyncio.to_thread(ai_fix.mesh_report, source_path)
    problem = _sanitize_mentions(text)
    try:
        proposal = await asyncio.to_thread(ai_fix.propose_fix, problem, job, mesh=mesh)
    except Exception as exc:  # noqa: BLE001 - a failed proposal changes nothing
        logger.warning('repair proposal failed: %r', exc)
        detail = ai_fix.reason(exc) if isinstance(exc, ai_fix.FixError) else 'the AI endpoint did not answer'
        await say(f'No AI fix could be prepared ({detail}), so nothing was changed.')
        return {'action': 'skip', 'reason': 'repair proposal failed'}
    # "fix it and make it bigger": the edit half goes with the fix, or is named.
    proposal, rest_note = ai_fix.merge_requested_edit(proposal, rest)
    try:
        ai_fix.check_file_fix(job, proposal)
        enriched = [await owned_worker.in_thread(edit_plan.enrich_plan, plan, job, source_path)
                    for plan in proposal.plans]
    except (edit_plan.PlanError, ai_fix.FixError) as exc:
        await say(f'The AI proposed a fix that cannot be applied ({ai_fix.reason(exc)}), '
                  'so nothing was changed.')
        return {'action': 'skip', 'reason': 'repair plan refused'}
    fixed_path, report = None, {}
    if proposal.geometry or proposal.mesh_repair:
        try:
            fixed_path, report = await intake_worker.build_fixed_copy(source_path, proposal, job_path.parent)
        except Exception as exc:  # noqa: BLE001 - an unbuildable fix changes nothing
            logger.warning('repair could not be built: %r', exc)
            detail = f' ({ai_fix.reason(exc)})' if isinstance(exc, ai_fix.FixError) else ''
            await say(f'That fix could not be built{detail}, so nothing was changed.')
            return {'action': 'skip', 'reason': 'repair could not be built'}
    preview_failed = False
    if fixed_path is not None:
        try:
            image_path = await asyncio.to_thread(ai_fix.preview_image, fixed_path,
                                                 fixed_path.parent / 'ai-fix-preview.png')
            await say('Preview of the fixed model (the original file is unchanged).\nMEDIA:'
                      + image_path)
        except Exception:  # noqa: BLE001 - said out loud below, not silently skipped
            preview_failed = True
    if mesh:
        report['walls'] = mesh.get('walls')
    lines = ai_fix.fix_lines(proposal, report)
    if rest_note:
        lines.append(rest_note)
    lines.append('Nothing is overwritten: the fix works on a copy, and applying it re-slices '
                 'and runs every check again.')
    if preview_failed:
        lines.append('(A preview of the fixed model could not be rendered on this install.)')
    choices = [ai_fix.APPLY_LABEL]
    openings = (report.get('mesh') or {}).get('openings') or []
    if openings:
        choices.append(ai_fix.APPLY_KEEP_OPENINGS_LABEL)
    choices.append('Cancel')
    timeout = _config.question_timeout_s()
    answer = await _h()._confirm(adapter, source, metadata, 'model-fix',
                                 '\n'.join(lines), choices, timeout,
                                 live_key=gateway._session_key_for_source(source))
    if answer not in (ai_fix.APPLY_LABEL, ai_fix.APPLY_KEEP_OPENINGS_LABEL):
        ai_fix.discard_fixed_copy(fixed_path)
        await say('No fix applied.')
        return {'action': 'skip', 'reason': 'repair declined'}
    if answer == ai_fix.APPLY_KEEP_OPENINGS_LABEL:
        # Rebuild with the designed openings left open, then apply that copy.
        ai_fix.discard_fixed_copy(fixed_path)
        try:
            fixed_path, report = await intake_worker.build_fixed_copy(
                source_path, proposal, job_path.parent, fill_openings=False)
        except Exception as exc:  # noqa: BLE001 - nothing applied
            detail = f' ({ai_fix.reason(exc)})' if isinstance(exc, ai_fix.FixError) else ''
            await say(f'Keeping the openings left nothing to repair{detail}; no fix applied.')
            return {'action': 'skip', 'reason': 'repair: nothing left with openings kept'}
    # The fix was built from the bytes read above; a source that changed since
    # (a new upload, a manual edit) gets no fix built for older bytes.
    if not ai_fix.source_unchanged(source_path, source_sha, edit_plan.file_sha256):
        ai_fix.discard_fixed_copy(fixed_path)
        await say('The model file changed while the fix was being prepared, so the fix was not '
                  'applied. Ask again to fix the current file.')
        return {'action': 'skip', 'reason': 'repair: source changed'}
    new_decisions = None
    if proposal.filament_map:
        # Re-resolve the remapped filaments against the routed printer's
        # slots, as the intake fix does (#985); an unresolvable mapping, or
        # one matching no filament in this job, changes nothing.
        resolver = None
        try:
            from print_handy.core import printer_state
            pid = job.get('printer_id') or _h()._routed_printer_id(source, gateway)
            fix_state = printer_state.load(**_h()._pkw(pid))
            resolver = lambda sel: jobs_filament.resolve_filament_selection(fix_state, sel)  # noqa: E731
        except Exception:
            logger.debug("could not build the filament resolver for the repair", exc_info=True)
        if resolver is None:
            ai_fix.discard_fixed_copy(fixed_path)
            await say('That filament mapping cannot be applied here (the printer state is '
                      'unavailable), so nothing was changed.')
            return {'action': 'skip', 'reason': 'repair filament map unavailable'}
        try:
            new_decisions = ai_fix.remapped_decisions(job, proposal.filament_map, resolver)
        except ai_fix.FixError as exc:
            ai_fix.discard_fixed_copy(fixed_path)
            await say(f'{ai_fix.reason(exc)}, so nothing was changed.')
            return {'action': 'skip', 'reason': 'repair filament map refused'}
    if fixed_path is not None:
        fixed_path = ai_fix.commit_fixed_copy(fixed_path, report)
    original = copy.deepcopy(job)  # restored verbatim if re-entry fails, as _edit_apply does
    ai_fix.apply_to_job(job, proposal, enriched, fixed_path=fixed_path, actor=actor,
                        problem=text, report=report, file_sha256=edit_plan.file_sha256,
                        color_decisions=new_decisions)
    if fixed_path is not None:
        # The clearance report and any acknowledgement describe the old file:
        # drop them so the intake analyses the fixed model afresh.
        job.pop('support_clearance', None)
        job.pop('clearance_acknowledgement', None)
    jobs_store.write_job(job_path.parent, job)
    try:
        result = await _edit_reenter(event, gateway, source, adapter, job)
    except Exception as exc:
        jobs_store.write_job(job_path.parent, original)
        logger.warning('repair re-entry failed: %r', exc)
        await say('The fix was built, but preparing the fixed job failed, so the job above is '
                  'unchanged. Nothing was started.')
        return {'action': 'skip', 'reason': 'repair re-entry failed'}
    await say('Fix applied to a copy (the original file is unchanged); the fixed job was '
              'prepared again above with every check, and approvals are asked again for its '
              'G-code. Say "undo" to go back to the original.')
    return result if isinstance(result, dict) else {'action': 'skip', 'reason': 'repair applied'}


async def _follow_up(event, gateway, source, adapter, instruction):
    """Run the instruction against the job the intake just prepared, through
    the same edit and question path a separate message would take."""
    import copy as _copy
    follow = _copy.copy(event)
    follow.text = instruction
    follow.media_urls = []
    follow.media_types = []
    follow.metadata = dict(getattr(event, 'metadata', None) or {})
    follow.message_id = f"{getattr(event, 'message_id', '') or 'msg'}:instruction"
    return await _dispatch(follow, gateway)


async def _dispatch(event, gateway, **kwargs):
    """Chat model edits (#903): vocabulary plans, AI proposals, undo —
    all confirmed, probe-verified, recorded, and re-approved."""
    source, adapter = _h()._control_gate(event, gateway)
    if source is None:
        return None
    if adapter is None:
        return {'action': 'skip', 'reason': 'edit UI delivery unavailable'}
    from print_handy.core import edit_plan
    from print_handy.core.link_intake import model_link
    from print_handy.core.prepared_intake import model_files
    text = str(getattr(event, 'text', '') or '')
    if model_link(text) or model_files(event):
        return None  # any fresh uploaded model(s) belong to intake, not old-job edits
    undo = bool(_EDIT_UNDO_RE.match(text.strip()))
    if not undo:
        # Routing precedence (#1524): an unambiguous deterministic
        # read-only intent ("How much purple PLA do I have?") is not an
        # edit, even when the fuzzy plan resolver would claim a word in
        # it ("pla" ~ a scale plan). The fallback's NL layer answers it.
        from print_handy.bot import natural_language as _nl
        if len(_nl.matching_intents(text)) == 1:
            _parsed = _nl.parse(text)
            if _parsed is not None and not _parsed.blocked \
                    and _parsed.effect == _nl.READ_ONLY:
                return None
    from print_handy.core import model_questions
    question_kind = None if undo else model_questions.classify(text)
    if question_kind is not None:
        return await _edit_question(event, gateway, source, adapter, question_kind)
    from print_handy.core import ai_fix as _ai_fix
    if not undo and _ai_fix.looks_like_repair(text):
        return await _repair_flow(event, gateway, source, adapter)
    resolve_error = None
    try:
        resolved = None if undo else edit_plan.resolve_request(text)
    except edit_plan.PlanError as exc:
        # A typed request whose values fall outside the plan bounds
        # (infill 200%, brim 30 mm): answer with the rejection below
        # instead of aborting the dispatch on ordinary invalid input.
        resolved, resolve_error = None, exc
    if resolve_error is None and not undo and resolved is None \
            and not edit_plan.looks_like_edit(text):
        return None
    metadata = {'thread_id': source.thread_id} if source.thread_id else None

    async def say(content):
        await adapter.send(chat_id=source.chat_id, metadata=metadata, content=content)

    if resolve_error is not None:
        await say(f'I cannot make that edit: {resolve_error} Nothing was changed. '
                  + edit_plan.vocabulary_text())
        return {'action': 'skip', 'reason': 'edit request refused'}

    root = _h()._state_dir() / 'model-link-intakes'
    found = _edit_current_job(root, source)
    if found is None:
        await say('There is no current model job in this channel to edit. Send a model link '
                  'or drop the file first, and I will prepare it.')
        return {'action': 'skip', 'reason': 'edit: no current job'}
    _receipt, job_path, job = found
    if undo:
        return await _edit_undo(event, gateway, source, adapter, job_path, job)
    lane = 'fuzzy'
    plan = None
    if resolved is not None and resolved[0] == 'pick':
        timeout = _config.question_timeout_s()
        labels = [edit_plan.describe_plan(candidate) for candidate in resolved[1]]
        answer = await _h()._confirm(adapter, source, metadata, 'model-edit',
                                f"Which edit did you mean for {job.get('title') or 'the current model'}?",
                                labels + ['Cancel'], timeout,
                                live_key=gateway._session_key_for_source(source))
        if answer not in labels:
            await say('No edit made.')
            return {'action': 'skip', 'reason': 'edit pick cancelled'}
        plan = resolved[1][labels.index(answer)]
    elif resolved is not None:
        plan = resolved[1]
    if plan is None:
        # The vocabulary could not resolve it: the AI lane may propose a
        # plan from the same vocabulary, or route a geometry change.
        cfg = _config.cfg()
        prompt = edit_plan.ai_prompt(_sanitize_mentions(text), job)
        try:
            reply = await _edit_ai_reply(cfg, source, prompt)
        except Exception as exc:
            logger.warning('edit AI lane failed: %r', exc)
            reply = None
        if reply is None:
            await say('I could not match that to an edit I can make. ' + edit_plan.vocabulary_text())
            return {'action': 'skip', 'reason': 'edit vocabulary shown'}
        try:
            route, payload = edit_plan.parse_ai_reply(reply)
        except edit_plan.PlanError as exc:
            await say(f'The AI proposed an edit I cannot use: {exc} Nothing was changed. '
                      + edit_plan.vocabulary_text())
            return {'action': 'skip', 'reason': 'edit AI plan rejected'}
        if route == 'geometry':
            return await _edit_geometry_route(event, gateway, source, adapter, job, payload)
        if route == 'none':
            await say('That does not sound like a model edit. ' + edit_plan.vocabulary_text())
            return {'action': 'skip', 'reason': 'edit AI declined'}
        plan, lane = payload, 'ai'
    if plan['kind'] == 'copies' and _edit_is_multipart(job):
        await say('Copies only work for jobs that print on one plate in one color right now; '
                  'this job is multi-part, so nothing was changed.')
        return {'action': 'skip', 'reason': 'edit copies refused for multi-part job'}
    source_path = Path(job.get('downloaded_file') or '')
    try:
        # Off the event loop: a rotation or lay flat reads and measures the whole mesh.
        plan = await owned_worker.in_thread(edit_plan.enrich_plan, plan, job,
                                            source_path if source_path.is_file() else None)
    except edit_plan.PlanError as exc:
        await say(f'I cannot make that edit: {exc} Nothing was changed.')
        return {'action': 'skip', 'reason': 'edit refused'}
    timeout = _config.question_timeout_s()
    answer = await _h()._confirm(adapter, source, metadata, 'model-edit',
                            f"Edit {job.get('title') or 'the current model'}: "
                            f"{edit_plan.describe_plan(plan)}?",
                            ['Yes, apply the edit', 'Cancel'], timeout,
                            live_key=gateway._session_key_for_source(source))
    if answer != 'Yes, apply the edit':
        await say('No edit made.')
        return {'action': 'skip', 'reason': 'edit declined'}
    return await _edit_apply(event, gateway, source, adapter, job_path, job, plan, lane=lane)
