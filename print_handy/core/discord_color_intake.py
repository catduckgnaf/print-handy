"""Deterministic Discord choices, using the installed adapter and clarify callbacks.

Called on the gateway event loop by the profile plugin. The read before a question
runs in a thread; the save stays on the loop. Never slices or prints.
"""
import asyncio
import json
from pathlib import Path
import uuid

from .. import settings
from . import owned_worker


def _visible_choices(question, choices):
    """Return the Discord prompt and at most four suggested button choices."""
    visible = list(choices[:4])
    prompt = question
    if len(choices) > 4:
        prompt += f" (Showing 4 of {len(choices)} options; additional options exist. Reply to request the remainder.)"
    return prompt, visible


async def collect(job_path, state, adapter, chat_id, session_key, metadata=None, timeout=None):
    """Ask the color questions of one job over Discord and save the choices.

    The whole flow runs in one inventory scope (#1155): the question build and
    every intake_color_choices pass share one inventory of the source, keyed
    by its content hash, instead of decoding a painted source again per pass.
    """
    from .source_colors import inventory_scope
    with inventory_scope():
        return await _collect(job_path, state, adapter, chat_id, session_key, metadata, timeout)


async def _collect(job_path, state, adapter, chat_id, session_key, metadata=None, timeout=None):
    from .prompts import gateway as _prompts
    from . import prompts as _prompt_wait
    cm = _prompts()
    from .. import printers
    from .model_job import build_slot_labels, build_tool_labels, FilamentWarningPending
    from ..jobs.prompts import intake_color_choices, record_filament_warning_acknowledgement
    from ..jobs.store import set_color_decisions, write_job, decisions_digest, _job_adapter
    from ..jobs.filament import resolve_filament_selection, configured_slots, position_limit
    from ..gcode.artifact import file_sha256
    from .source_colors import (inventory, prompts, canonical_prompts, validate_decisions,
                                distinct_source_colours, prompt_source_colour, color_groups,
                                propose_mapping, remembered_color_mapping, mapping_summary,
                                remember_color_mapping)
    path = Path(job_path)
    timeout = settings.current()["discord"]["question_timeout_s"] if timeout is None else timeout

    def read_job():
        job = json.loads(path.read_text())
        manifest = inventory(job['downloaded_file'])
        schema = job.get('color_schema')
        if schema not in (None, 'part_slots_v1'):
            raise ValueError('unknown color decision schema')
        # A job with a plate selection is asked only about the selected plates'
        # colors; unselected plates never prompt (#1110 Phase B).
        selected_plates = job.get('selected_plates') or None
        questions = (canonical_prompts(manifest, selected_plate_ids=selected_plates)
                     if schema == 'part_slots_v1' else prompts(manifest, selected_plate_ids=selected_plates))
        if job.get('color_manifest', {}).get('source_sha256') != manifest['source_sha256']:
            raise ValueError('source changed before Discord presentation')
        job_adapter = _job_adapter(job)
        selections = [resolve_filament_selection(state, dict(label, slot=int(slot)))
                      for slot, label in sorted(configured_slots(state).items())]
        return job, manifest, schema, selected_plates, questions, job_adapter, selections

    job, manifest, schema, selected_plates, questions, job_adapter, selections = (
        await owned_worker.in_thread(read_job))
    source_hash = manifest['source_sha256']
    multi_tool = job_adapter.tool_based
    # A tool_based printer's positions are tools, never slots (#346, #1198).
    labels = build_tool_labels(selections) if multi_tool else build_slot_labels(selections)
    if not labels or len(labels) > position_limit(job_adapter) or len(set(labels)) != len(labels):
        raise ValueError('Discord requires one to four distinct configured toolheads' if multi_tool
                         else 'Discord requires one to four distinct configured slots')

    def refuse_over_capacity():
        # One colour per toolhead (#346): more distinct source colours than
        # toolheads can never be assigned; refuse before asking.
        colours = distinct_source_colours(manifest)
        if len(colours) > job_adapter.tool_count:
            raise printers.MultiColorUnsupported(
                f"{job_adapter.label} has {job_adapter.tool_count} toolheads and prints one color "
                f"per toolhead; this source uses {len(colours)} colors. Reduce the source to at "
                f"most {job_adapter.tool_count} colors or use a printer with more toolheads")

    async def ask(question, choices):
        from .link_intake import CANCEL_LABEL, PromptCancelled
        prompt, visible = _visible_choices(question, choices)
        offered = visible + [CANCEL_LABEL]
        cid = uuid.uuid4().hex
        cm.register(cid, session_key, prompt, offered)
        try:
            result = await adapter.send_clarify(chat_id=str(chat_id), question=prompt,
                choices=offered, clarify_id=cid, session_key=session_key, metadata=metadata)
            if not result.success:
                raise RuntimeError('Discord color prompt delivery failed')
            answer = await _prompt_wait.await_answer(cid, timeout, registry=cm)
            if answer == CANCEL_LABEL:
                raise PromptCancelled('cancelled')
            if answer not in choices:
                raise RuntimeError('Discord color choice cancelled, expired or noncanonical; no decisions saved')
            return choices.index(answer)
        finally:
            # Cleanup only this prompt, never another pending gateway question.
            cm.resolve_gateway_clarify(cid, cm.CANCELLED)
            cm.wait_for_response(cid, 0.001)

    async def ask_one(row, taken):
        """Ask one colour question. On a multi_tool printer a toolhead already
        assigned a different source colour is not offered again (#346)."""
        if not multi_tool:
            return selections[await ask(row['question'], labels)]['slot']
        colour = prompt_source_colour(manifest, row)
        offered = [(label, sel) for label, sel in zip(labels, selections)
                   if taken.get(sel['slot'], colour) == colour]
        slot = offered[await ask(row['question'], [label for label, _ in offered])][1]['slot']
        taken[slot] = colour
        return slot

    async def intake_with_warning_round(**kwargs):
        """intake_color_choices with the filament warn-and-accept round.

        Filament findings (unknown usage, a damaged usage claim) no longer
        refuse the color flow (owner ruling, catduck, 2026-11-10): they are
        presented once, and only an explicit acceptance — recorded bound to
        the exact warnings, the source and the selected plates — lets the
        same intake run again and save the choices. Cancelling the warning
        question cancels the flow (ask raises PromptCancelled) and saves
        nothing.
        """
        try:
            intake_color_choices(path, state, **kwargs)
        except FilamentWarningPending as pending:
            await ask('Filament warnings for this print:\n'
                      + '\n'.join('- ' + w for w in pending.warnings)
                      + '\nAccept these warnings and save the color choices?',
                      ['Accept the warnings and continue'])
            record_filament_warning_acknowledgement(
                path, warnings=pending.warnings, source_sha256=pending.source_sha256,
                selected_plates=pending.selected_plates, via='discord_color_choices')
            intake_color_choices(path, state, **kwargs)

    async def ask_slots_dict(groups=None, taken=None):
        """Ask one question per color group (#1473): numbered siblings and
        parts sharing an author color share one question; answers expand
        back to every decision key in the group. ``taken`` seeds the
        toolheads a partly accepted proposal already claimed (#1487 review)."""
        taken = dict(taken or {})
        picked = {}
        for group in (groups if groups is not None
                      else color_groups(manifest, selected_plate_ids=selected_plates)):
            first = group['rows'][0]
            note = f" (designer color: {group['author_label']})"
            question = (first['question'] if len(group['rows']) == 1
                        else f"Choose the color/material for {group['label']}{note}")
            row = {'key': first['key'], 'source_extruder': first.get('source_extruder'),
                   'question': question}
            slot = await ask_one(row, taken)
            for decision_key in group['keys']:
                picked[decision_key] = slot
        return picked

    async def ask_slots(groups=None):
        # Numbered siblings (Stencil 1/2/3) share one question; answers expand back to canonical order.
        taken = {}
        if schema != 'part_slots_v1':
            return [await ask_one(row, taken) for row in questions]
        picked = await ask_slots_dict(groups)
        return [picked[row['key']] for row in questions]

    if job.get('color_decisions'):
        await owned_worker.in_thread(validate_decisions, manifest, job['color_decisions'], state,
                                     resolve_filament_selection, selected_plate_ids=selected_plates)
        if (schema != 'part_slots_v1' or job['color_decisions'].get('mode') != 'per_part'):
            raise ValueError('source-bound color decisions already exist; refusing to replace or replay them')
        old_decisions = job['color_decisions']
        if multi_tool:
            refuse_over_capacity()
        groups = await owned_worker.in_thread(color_groups, manifest, selected_plate_ids=selected_plates)
        # The save below writes this copy of the job back. Other handlers can write JOB.json while
        # the reads above are in a thread, so take the copy again, right before the first question.
        job = json.loads(path.read_text())
        slots = await ask_slots(groups)
        latest = json.loads(path.read_text())
        if file_sha256(latest['downloaded_file']) != source_hash:
            raise ValueError('source changed during Discord selection; no decisions saved')
        if latest.get('color_decisions') != old_decisions:
            raise ValueError('concurrent color decision update; no decisions overwritten')
        if (latest.get('artifact_binding') != job.get('artifact_binding') or
                latest.get('derived_plates') != job.get('derived_plates') or
                latest.get('gcode') != job.get('gcode')):
            raise ValueError('derived artifact changed during Discord selection; no decisions overwritten')
        await intake_with_warning_round(mode='per_part', slots=slots)
        updated = json.loads(path.read_text())
        decisions = updated.get('color_decisions')
        validate_decisions(manifest, decisions, state, resolve_filament_selection,
                           selected_plate_ids=selected_plates)
        if decisions_digest(old_decisions) == decisions_digest(decisions):
            # Restore the original job atomically; intake_color_choices is the
            # canonical validator, but the user did not make a change.
            tmp = path.with_suffix(path.suffix + '.tmp')
            tmp.write_text(json.dumps(latest, indent=2) + '\n')
            __import__('os').replace(tmp, path)
            return {'status': 'COLOR_CHOICES_UNCHANGED', 'job_json': str(path),
                    'source_sha256': source_hash, 'mode': 'per_part',
                    'decisions': decisions, 'sliced': False, 'uploaded': False, 'started': False}
        set_color_decisions(job, decisions)
        write_job(path.parent, job)
        remember_color_mapping(manifest, selections, decisions.get('choices') or {})
        return {'status': 'COLOR_CHOICES_SAVED', 'job_json': str(path),
                'source_sha256': source_hash, 'mode': 'per_part', 'slots': slots,
                'decisions': decisions, 'sliced': False, 'uploaded': False, 'started': False}
    noun = 'stencils' if all('stencil' in str(p.get('name', '')).lower() for p in manifest['parts']) else 'parts'
    noun = 'stencils' if schema != 'part_slots_v1' else noun
    slots = mode = None
    groups = None  # set below for part_slots_v1; reused by the legacy per-part path
    if schema == 'part_slots_v1':
        # #1473: offer a remembered or proposed mapping first. It is a
        # default, never a decision: only the operator's tap applies it.
        groups = await owned_worker.in_thread(color_groups, manifest, selected_plate_ids=selected_plates)
        if len(groups) >= 2:
            if multi_tool:
                refuse_over_capacity()
            remembered = await owned_worker.in_thread(remembered_color_mapping, manifest, selections,
                                                      selected_plate_ids=selected_plates,
                                                      groups=groups)
            proposal = None if remembered else await owned_worker.in_thread(
                propose_mapping, manifest, selections, selected_plate_ids=selected_plates,
                groups=groups)
            if remembered or (proposal and proposal['matched']):
                if remembered:
                    offer = (f"Same colors as last time for this file? "
                             f"{mapping_summary(remembered['groups'])}")
                    options = ['Same colors as last time', 'Change colors',
                               'One color for everything']
                elif proposal['complete']:
                    offer = (f"Colors for these parts: {mapping_summary(proposal['groups'])}. "
                             'Use these colors?')
                    options = ['Use these colors', 'Change colors', 'One color for everything']
                else:
                    offer = (f"I can match some of these colors to loaded spools: "
                             f"{mapping_summary(proposal['groups'])}. "
                             'Use those and pick the rest?')
                    options = ['Use these and pick the rest', 'Pick every color',
                               'One color for everything']
                pick = await ask(offer, options)
                if pick == 2:
                    slots = [selections[await ask(f'Choose the one color for all {noun}', labels)]['slot']]
                    mode = 'single_color'
                elif remembered and pick == 0:
                    if multi_tool:
                        refuse_over_capacity()
                    slots = [remembered['choices'][row['key']] for row in questions]
                    mode = 'per_part'
                elif proposal and proposal['complete'] and pick == 0:
                    if multi_tool:
                        refuse_over_capacity()
                    by_key = {k: g['slot'] for g in proposal['groups'] for k in g['keys']}
                    slots = [by_key[row['key']] for row in questions]
                    mode = 'per_part'
                else:
                    if multi_tool:
                        refuse_over_capacity()
                    picked = {}
                    pending = []
                    claimed = {}
                    for group in (proposal['groups'] if proposal else groups):
                        if pick == 0 and group.get('slot') is not None:
                            for k in group['keys']:
                                picked[k] = group['slot']
                            if multi_tool:
                                claimed[group['slot']] = prompt_source_colour(manifest, group['rows'][0])
                        else:
                            pending.append(group)
                    picked.update(await ask_slots_dict(pending, claimed))
                    slots = [picked[row['key']] for row in questions]
                    mode = 'per_part'
    if mode is None:
        mode_index = await ask(
            f'How should the required {noun} be colored?',
            [f'Preserve colors per {noun[:-1]}/source region', f'All {noun} same color'])
        if mode_index == 1:
            slots = [selections[await ask(f'Choose the one color for all {noun}', labels)]['slot']]
            mode = 'single_color'
        else:
            if multi_tool:
                refuse_over_capacity()
            # The groups built for the offer, when there were any: no second
            # per-part grouping pass for the legacy questions (#1499).
            slots = await ask_slots(groups)
            mode = 'per_part'
    latest = json.loads(path.read_text())
    if file_sha256(latest['downloaded_file']) != source_hash:
        raise ValueError('source changed during Discord selection; no decisions saved')
    if latest.get('color_decisions') != job.get('color_decisions'):
        raise ValueError('concurrent color decision update; no decisions overwritten')
    await intake_with_warning_round(mode=mode, slots=slots)
    saved = json.loads(path.read_text()).get('color_decisions')
    validate_decisions(manifest, saved, state, resolve_filament_selection,
                       selected_plate_ids=selected_plates)
    if mode == 'per_part':
        # #1473: remember the accepted mapping for the next post of this file.
        remember_color_mapping(manifest, selections, saved.get('choices') or {})
    return {'status': 'COLOR_CHOICES_SAVED', 'job_json': str(path),
            'source_sha256': source_hash, 'mode': mode, 'slots': slots,
            'decisions': saved, 'sliced': False, 'uploaded': False, 'started': False}
