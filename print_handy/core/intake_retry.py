"""Retry a refused start: the single-use claim every Retry shares, and the chat Retry (#2191, #2209).

Discord draws its Retry as a receipt-bound button on the start prompt
(``print_alert_buttons.retry_custom_id``). Telegram, Matrix and the Web UI ask the same
thing as an intake question under the refusal, through the action each already uses for
questions: Telegram's inline keyboard, the Web UI chat's buttons, and Matrix's numbered
choice list (Matrix has no buttons). A 64-hex intake id does not fit Telegram's 64-byte
callback data, so the question's clarify id carries the press and the intake that asked
keeps the receipt it refers to.

Both paths claim the receipt here before anything reaches the printer: only a confirmed
pre-upload refusal that names its exact G-code can be retried, and the claim is written to
disk first, so a second press cannot run beside the first. The start itself is
``print_next.start`` with every guard a first start runs.
"""
import asyncio
import fcntl
import json
import logging
from pathlib import Path

from . import _external, printer_state

logger = logging.getLogger(__name__)

RETRY_LABEL = 'Retry'
RETRY_QUESTION = 'Retry this start? The printer is checked again first.'
CHECKING_TEXT = 'Checking the printer again before retrying this prepared print.'
STARTED_FALLBACK_TEXT = 'Start accepted by the printer; /print-status shows its status.'
ALREADY_RUNNING_TEXT = 'That retry is already running. Nothing more started.'
CLOSED_TEXT = 'Retry closed. Nothing more was started. Send the model link or file again to retry.'
UNCERTAIN_TEXT = ('The printer did not confirm the start result. Check its screen before taking action. '
                  'Do not retry until the printer state is known.')
_PRESS_RETRY = 'then press Retry.'
_CHOOSE_RETRY = 'then choose Retry below.'


class RetryUnavailable(ValueError):
    """This receipt cannot be retried; the message says why, in chat words."""


def _write(receipt_path, receipt):
    printer_state.atomic_write_json(receipt_path, receipt)


def retryable(receipt, receipt_id=None):
    """True for a confirmed pre-upload refusal that names the exact G-code it refused."""
    from .prepared_intake import _safe_preupload_refusal
    target = receipt.get('retry_target')
    return bool((receipt_id is None or receipt.get('intake_id') == receipt_id)
                and receipt.get('status') == 'START_REFUSED'
                and receipt.get('uploaded') is not True and receipt.get('started') is not True
                and _safe_preupload_refusal(receipt.get('start_refusal_detail'))
                and isinstance(target, dict) and target.get('gcode') and target.get('gcode_sha256'))


def claim(receipt_path, receipt_id, prompt_message_id=None):
    """Read, check and single-use-claim a refused start's receipt. Blocking: run it off the loop.

    Returns ``(receipt, target)``; ``target`` is None when a retry of this receipt is already
    running. ``prompt_message_id``, when given, must be the message the Retry was drawn on
    (Discord's button); a chat question is bound by its own clarify id instead.
    Raises RetryUnavailable when the receipt is not a confirmed pre-upload refusal.
    """
    path = Path(receipt_path)
    # The bot and Web UI can be separate processes sharing the receipts.
    # Lock a stable sidecar, not the receipt inode which is atomically replaced.
    with path.with_suffix('.retry.lock').open('a') as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        receipt = json.loads(path.read_text())
        if receipt.get('status') == 'RETRYING':
            return receipt, None
        if not retryable(receipt, receipt_id):
            raise RetryUnavailable('this is not a confirmed pre-upload refusal')
        if prompt_message_id is not None and str(receipt.get('start_prompt_message_id') or '') != str(prompt_message_id):
            raise RetryUnavailable('this Retry button no longer matches the saved prompt')
        receipt['status'] = 'RETRYING'
        _write(path, receipt)
        return receipt, receipt['retry_target']


def chat_refusal_text(text):
    """Refusal guidance for a post that has the chat Retry question under it."""
    return str(text or '').replace(_PRESS_RETRY, _CHOOSE_RETRY)


async def _start(target):
    """``print_next.start`` for a claimed target. An exception is never a refusal.

    print-now may already have uploaded or started the plate when it raises, so the
    outcome is uncertain and no Retry is offered on it.
    """
    try:
        return await _external.load('print_next').start(target)
    except Exception as exc:
        logger.exception('pre-upload retry failed')
        return False, (f'UNCERTAIN: the start ended with an unexpected error: {exc}. '
                       'The plate may already have uploaded or started.')


def record_outcome(receipt_path, receipt, ok, detail):
    """Save a retry's outcome on its receipt. Returns 'started', 'refused' or 'uncertain'. Blocking."""
    from .prepared_intake import _printer_rejected, _raw_preupload_refusal, _safe_preupload_refusal, classify_start
    if ok:
        # The same reading the first start gets: a start the printer has not
        # confirmed is START_PENDING, never STARTED.
        started_as = classify_start(ok, detail)
        receipt.update(status=started_as.status, started=started_as.started, uploaded=True,
                       start_outcome=started_as.outcome, start_refusal_detail='')
        outcome = 'started'
    elif _safe_preupload_refusal(detail):
        receipt.update(status='START_REFUSED', started=False, start_refusal_detail=str(detail),
                       uploaded=_printer_rejected(_raw_preupload_refusal(detail)))
        outcome = 'refused'
    else:
        receipt.update(status='START_UNCERTAIN', started=None, uploaded=None, start_refusal_detail=str(detail))
        outcome = 'uncertain'
    _write(receipt_path, receipt)
    return outcome


def _started_text(detail, job, plate, suffix):
    """The start post of a retried start, as the intake words a first start off Discord.

    Only Discord posts can be edited by the listener after warmup, so a start that is
    still preparing says so instead of promising an update.
    """
    from .prepared_intake import start_unknown_message
    print_next = _external.load('print_next')
    if print_next.start_unresolved(print_next.start_outcome(detail)) or print_next.outcome_unreadable(detail):
        return start_unknown_message(detail)
    message = _external.load('discord_print_summary').format_started(job, plate) + suffix
    if print_next.still_preparing(detail):
        message = message.replace('Print started:', 'Start sent:', 1)
        message += '\nThe printer has not reported printing yet; /print-status shows its status.'
    return message


async def offer(adapter, source, key, metadata, receipt_path, wait_s=None, *, live_key=None,
                job=None, plate=None, started_suffix=''):
    """Ask Retry under a refused start's post until it starts, is cancelled or expires.

    For the platforms whose start prompt is not a Discord message (Telegram, Matrix, the
    Web UI). Retry is a print approval: only the approval user can press it. Yolo never
    presses it: the question goes through ``link_intake.ask`` directly, so a person decides
    every retry. A retry refused on a material warning offers Print as sliced beside Retry,
    for that one attempt, as Discord's Retry does (#1336). Returns the last outcome:
    'started', 'refused', 'uncertain', 'closed' (cancelled or expired) or 'unavailable'.
    Never raises.
    """
    from . import material_accept
    from .link_intake import ask
    from .prepared_intake import _launch_refusal_text, _no_retry_button, with_starter

    async def post(text):
        try:
            await adapter.send(chat_id=str(source.chat_id), content=text, metadata=metadata)
        except Exception:
            logger.debug('could not post the retry outcome', exc_info=True)

    scrub = _external.load('discord_print_summary').scrub
    outcome, warnings = 'refused', []
    try:
        receipt_id = Path(receipt_path).stem
        while outcome == 'refused':
            choices = [RETRY_LABEL] + ([material_accept.print_label(warnings)] if warnings else [])
            try:
                pick = await ask(adapter, source, key, RETRY_QUESTION, choices, wait_s,
                                 live_key=live_key, approval=True)
            except Exception as exc:
                # Cancel, an expired question or an undeliverable one: nothing was started.
                logger.info('chat retry not taken: %s', type(exc).__name__)
                await post(CLOSED_TEXT)
                return 'closed'
            try:
                receipt, target = await asyncio.to_thread(claim, receipt_path, receipt_id)
            except (OSError, ValueError) as exc:
                reason = str(exc) if isinstance(exc, RetryUnavailable) else 'its saved record could not be read'
                await post(f'Retry unavailable: {reason}. Nothing started.')
                return 'unavailable'
            if target is None:
                await post(ALREADY_RUNNING_TEXT)
                return 'unavailable'
            attempt = with_starter(target, source)
            if pick == 1 and warnings:
                # This attempt only, these warnings only; start() re-checks everything else.
                attempt['accept_material'] = sorted({w['key'] for w in warnings})
            await post(CHECKING_TEXT)
            ok, detail = await _start(attempt)
            outcome = await asyncio.to_thread(record_outcome, receipt_path, receipt, ok, detail)
            if outcome == 'started':
                logger.info('chat retry start accepted plan=%s part=%s', target.get('plan_id'), target.get('part_id'))
                try:
                    started = _started_text(detail, job, plate, started_suffix)
                except Exception:
                    logger.exception('could not build the start post for a retried start')
                    started = STARTED_FALLBACK_TEXT
                await post(started)
            elif outcome == 'uncertain':
                await post(UNCERTAIN_TEXT)
            elif receipt.get('uploaded') is True:
                # The printer has the file now: no longer a pre-upload refusal, so no Retry.
                await post(_no_retry_button(scrub(_launch_refusal_text(detail))))
                return outcome
            else:
                warnings = material_accept.pending(detail)
                if warnings:
                    await post(f'Did not start.\n{material_accept.question(warnings)}\n'
                               f'{material_accept.reslice_message(warnings)}')
                else:
                    await post(chat_refusal_text(scrub(_launch_refusal_text(detail))))
        return outcome
    except Exception:
        logger.exception('chat retry failed')
        return 'unavailable'
