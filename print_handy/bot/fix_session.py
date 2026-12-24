"""Conversational AI fix session for problem files (#1778).

When AI is ready and an intake finds problems, offer "Work on this with AI".
Choosing it (or mentioning the bot with a file + fix request) opens a session
bound to that job, user and thread/channel.

Follow-up messages from that user in that thread go to the session without a
mention, until the user accepts a fixed file, cancels, or the session times
out (default 30 min idle). Other users' messages are ignored. Commands still
work normally.

Each turn is tool-driven and verified: the AI proposes steps from the closed
vocabulary plus the geometry tools from #1777; Print Handy runs them
deterministically, checks each repaired copy (one watertight body, no risky
clearance, and no new slicer warnings when sliced with the printer's current
profile), and reports the result with the slicer's time and filament estimate.
Accepting the fixed file repoints the job at the copy and re-enters normal
intake with every gate and confirm-before-print. The original file is never
overwritten.
"""
from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

WORK_WITH_AI_LABEL = 'Work on this with AI'
SESSION_START = "I'm listening in this thread until you accept or cancel."
SESSION_END_ACCEPT = 'Session ended: the fixed file was accepted. Re-entering normal intake.'
SESSION_END_CANCEL = 'Session ended: cancelled. The original file is unchanged.'
SESSION_END_TIMEOUT = 'Session ended: idle timeout. The original file is unchanged.'
BUSY_REPLY = ('A repair step is still running. Send your message again when it '
              'finishes. Nothing was changed.')

DEFAULT_IDLE_TIMEOUT_S = 30 * 60

# Model calls in one user turn. A round that only ran read-only diagnosis tools
# sends their results back to the model for another round, so it can choose a
# repair from what the scans found; a round with a repair, or with no tool
# calls, ends the turn. The bound keeps a turn from looping on the endpoint.
MAX_TOOL_ROUNDS = 4
# Characters of tool results sent back to the model per round.
MAX_RESULT_CHARS = 6000

_SESSIONS: dict[tuple, 'FixSession'] = {}
# One notice per expired session, taken by the next message from that user.
_TIMEOUT_NOTICES: dict[tuple, str] = {}


@dataclass
class FixSession:
    user_id: str
    chat_id: str
    thread_id: str | None
    job_path: Path
    original_file: Path
    current_file: Path
    started_at: float = field(default_factory=time.time)
    last_activity: float = field(default_factory=time.time)
    accepted: bool = False
    cancelled: bool = False
    history: list[dict] = field(default_factory=list)
    skill_session: Any = None  # print_repair.Session once loaded
    # This turn's earlier rounds: (the model's plan, the tool results sent back).
    # Cleared at the start of every turn; read by the model call (#1777).
    rounds: list[tuple[str, str]] = field(default_factory=list)
    # One turn or acceptance at a time: acceptance must not repoint the job while a
    # turn can still change current_file (#1778 review).
    lock: Any = field(default_factory=threading.Lock, repr=False, compare=False)

    @property
    def key(self) -> tuple:
        return (str(self.user_id), str(self.chat_id), self.thread_id)

    def touch(self) -> None:
        self.last_activity = time.time()

    def expired(self, timeout_s: float = DEFAULT_IDLE_TIMEOUT_S) -> bool:
        return (time.time() - self.last_activity) > timeout_s

    def active(self, timeout_s: float = DEFAULT_IDLE_TIMEOUT_S) -> bool:
        return not self.accepted and not self.cancelled and not self.expired(timeout_s)


def start_session(user_id: str, chat_id: str, thread_id: str | None,
                  job_path: Path, original_file: Path) -> FixSession:
    key = (str(user_id), str(chat_id), thread_id)
    _TIMEOUT_NOTICES.pop(key, None)
    if key in _SESSIONS:
        _SESSIONS[key].cancelled = True
    session = FixSession(
        user_id=str(user_id),
        chat_id=str(chat_id),
        thread_id=thread_id,
        job_path=job_path,
        original_file=original_file,
        current_file=original_file,
    )
    # Bind the skill session to the job folder
    try:
        from print_handy.skills.print_repair import Session as SkillSession
        session.skill_session = SkillSession(job_path.parent)
    except Exception:
        logger.exception('could not load print_repair Session')
    _SESSIONS[key] = session
    logger.info('started AI fix session for %s in %s/%s', user_id, chat_id, thread_id)
    return session


def get_session(user_id: str, chat_id: str, thread_id: str | None,
                timeout_s: float = DEFAULT_IDLE_TIMEOUT_S) -> FixSession | None:
    key = (str(user_id), str(chat_id), thread_id)
    session = _SESSIONS.get(key)
    if session is None or not session.active(timeout_s):
        if session is not None and session.expired(timeout_s) and not session.cancelled and not session.accepted:
            session.cancelled = True
            _SESSIONS.pop(key, None)
            _TIMEOUT_NOTICES[key] = SESSION_END_TIMEOUT
            logger.info('AI fix session timed out for %s', key)
        return None
    session.touch()
    return session


def take_timeout_notice(user_id: str, chat_id: str, thread_id: str | None) -> str | None:
    """The idle-timeout message for this user and thread, once.

    ``get_session`` records it when the session expires. The chat handler
    sends it on the next message and does not treat that message as a turn.
    """
    return _TIMEOUT_NOTICES.pop((str(user_id), str(chat_id), thread_id), None)


def end_session(session: FixSession, reason: str = 'cancel') -> str:
    session.cancelled = True
    session.accepted = reason == 'accept'
    if reason == 'accept':
        return SESSION_END_ACCEPT
    if reason == 'timeout':
        return SESSION_END_TIMEOUT
    return SESSION_END_CANCEL


def offer_label(ai_ready: bool) -> str | None:
    return WORK_WITH_AI_LABEL if ai_ready else None


# A repair request about the attached file in the owner's own words, beyond
# the #978 phrases: "fix this file", "fix this model so it prints without
# supports" (the 2026-11-21 messages that became plain print intakes). When a
# "so ..." goal is given, it counts as a model repair only if the goal describes
# the model (shape, supports, holes, fit) rather than printer or slicer
# settings (#2145). A session starts on it only with a model file attached.
_FILE_FIX_RE = re.compile(
    r"^\s*(?:please\s+|can\s+you\s+|could\s+you\s+)?(?:fix|repair|mend)\s+"
    r"(?:this|it|that|the|my)"
    r"(?:\s+(?:file|model|mesh|part|stl|3mf|print))?"
    r"(?:\s+(?:for\s+(?:me|my\s+printer)|up))?"
    r"(?:\s+so(?:\s+that)?\s+(?P<goal>\S.*?))?"
    r"(?:\s+please)?\s*[.!?]*\s*$",
    re.IGNORECASE | re.DOTALL)

_MODEL_REPAIR_GOAL_RE = re.compile(
    r"\b(?:supports?|overhangs?|bridg(?:e|es|ing)|floating|islands?|cantilevers?|"
    r"flat|flush|level|upright|straight|base|bottom|underside|sits?|lies?|lays?|"
    r"stands?|orient(?:ed|ation)?|tilt(?:ed|s)?|slant(?:ed|s)?|angl(?:e|ed|es)|"
    r"holes?|gaps?|cracks?|splits?|broken|manifold|watertight|solids?|mesh(?:es)?|"
    r"geometry|shapes?|walls?|thin|thick(?:en|ness)?|hollow|shells?|normals?|"
    r"invert(?:ed)?|flipp(?:ed|s)?|inside[- ]out|intersect(?:s|ing|ion)?|"
    r"detach(?:ed)?|disconnect(?:ed)?|separat(?:e|ed)|merg(?:e|ed|ing)|join(?:s|ed)?|"
    r"bod(?:y|ies)|parts?|clearances?|tolerances?|printable|trim(?:med|s)?|"
    r"cuts?|sinks?|sunk|chamfers?|fillets?|bevels?|slopes?|ramps?|shel(?:f|ves)|"
    r"ledges?|lips?|tabs?|pegs?|pins?|joints?|snaps?|hinges?|recess(?:es)?|pockets?|"
    r"fits?\s+(?:together|inside|onto|on(?:\s+the)?\s+(?:bed|plate)|the\s+(?:bed|plate)))\b",
    re.IGNORECASE)

_SETTINGS_GOAL_RE = re.compile(
    r"\b(?:slots?\s*\d+|filament\s+slot|spools?(?:\s*#?\d+)?|tools?\s*\d+|extruders?\s*\d+|"
    r"(?:use|uses|using|switch(?:es)?\s+to|pick)\s+(?:a\s+|the\s+)?(?:slot|spool|tool|filament|color|colour|extruder)|"
    r"color|colour|pla|petg|abs|asa|tpu|nylon|"
    r"(?:bed|hotend|hot\s*end|nozzle|extruder|chamber)\s+"
    r"(?:temp(?:erature)?s?|heat|hotter|cooler|warmer|colder|gets?\s+|runs?\s+|"
    r"(?:is|at|to|=)\s*(?:\d|hotter|cooler|warmer|colder|high|low|set))|"
    r"hotter|cooler|warmer|colder|temp(?:erature)?s?|degrees?|fan\s+speed|cooling|"
    r"infill|layer\s+height|brim|raft|skirt|retraction|flow\s+rate|z[- ]?offset|"
    r"print\s+speed|faster|slower|copies)\b|°\s*[cf]\b",
    re.IGNORECASE)


def is_fix_instruction(text: str) -> bool:
    """Whether ``text`` is a model repair request that may start a session.

    The shared #978 repair reading counts, and so does a request about the
    file itself ("fix this file", "fix this so it prints without supports").
    A "fix it so ..." request counts only when the goal is about the model,
    not printer or slicer settings. The #985 guards hold for both: a question
    about a defect ("How do I fix this layer shift?") and a request about
    the printer itself ("fix this printer") are never repair requests.
    """
    from print_handy.core import ai_fix
    is_repair, _ = ai_fix.split_repair_request(text)
    if is_repair:
        return True
    text = str(text or '').strip()
    if ai_fix._QUESTION_RE.match(text) or ai_fix._PRINTER_OBJECT_RE.search(text):
        return False
    match = _FILE_FIX_RE.match(text)
    if not match:
        return False
    goal = match.group('goal')
    if not goal:
        return True
    return bool(_MODEL_REPAIR_GOAL_RE.search(goal)) and not _SETTINGS_GOAL_RE.search(goal)


# Only an explicit "accept" ends the session with the fixed file. "yes" and
# "do it" answer the model's own questions ("Shall I also sink it 1 mm?") and
# are ordinary turns (#1778 review).
_ACCEPT = frozenset(('accept',))
_CANCEL = frozenset(('cancel', 'abort', 'stop', 'nevermind'))


def _same_path(left, right) -> bool:
    try:
        return Path(left).resolve() == Path(right).resolve()
    except OSError:
        return str(left) == str(right)


def _file_bytes(path) -> bytes | None:
    try:
        return Path(path).read_bytes()
    except OSError:
        return None


def _tool_schemas(session: FixSession) -> list:
    """OpenAI function schemas for the bound print-repair session (``TOOLS``)."""
    if session.skill_session is None:
        return []
    from print_handy.skills.print_repair.tools import openai_tools
    return openai_tools()


# Absolute paths (POSIX or Windows) in a tool or library error: only the last
# component is shown in chat, never the host's directory layout.
_ABS_PATH_RE = re.compile(r"(?:\b[A-Za-z]:[\\/]|(?<![\w.])/)(?:[^\s'\"\\/]+[\\/])+([^\s'\"\\/]+)")


def safe_text(text, limit: int = 1500) -> str:
    """Text that is safe to post: no mentions, links, newlines or absolute paths (#902)."""
    from print_handy.core import ai_fix
    return ai_fix.clean_summary(_ABS_PATH_RE.sub(r'\1', str(text or '')), limit=limit)


def _tool_failure(outcome) -> str | None:
    """The error string when a ``Session.run`` result is not a real success."""
    if not isinstance(outcome, dict) or not outcome.get('ok'):
        if isinstance(outcome, dict):
            return safe_text(outcome.get('error') or 'the tool failed', 300)
        return 'the tool failed'
    result = outcome.get('result')
    if isinstance(result, dict) and result.get('ok') is False:
        return safe_text(result.get('error') or 'the tool failed', 300)
    return None


def _remember(session: FixSession, reply: str, *, accepted: bool = False,
              cancelled: bool = False) -> dict[str, Any]:
    session.history.append({'role': 'assistant', 'content': reply, 'ts': time.time()})
    return {'reply': reply, 'accepted': accepted, 'cancelled': cancelled}


def _diagnosis_tools() -> frozenset:
    from print_handy.skills.print_repair.tools import DIAGNOSIS_TOOLS
    return DIAGNOSIS_TOOLS


def _only_diagnosis(calls) -> bool:
    """True when every call names a read-only diagnosis tool."""
    names = _diagnosis_tools()
    return bool(calls) and all(isinstance(call, dict) and call.get('name') in names
                               for call in calls)


def _feedback_text(feedback: list[dict]) -> str:
    """The round's tool results as JSON for the model, clipped to ``MAX_RESULT_CHARS``."""
    text = json.dumps(feedback, default=str)
    if len(text) > MAX_RESULT_CHARS:
        text = text[:MAX_RESULT_CHARS] + ' ...(cut)'
    return text


def _run_tool_calls(session: FixSession, calls,
                    feedback: list | None = None) -> tuple[str | None, list[str]]:
    """Execute tool calls. Returns the last new mesh (workspace-relative) and errors.

    ``current_file`` moves only to a workspace file whose bytes differ from
    the file the session is already holding. The original is never overwritten.
    When ``feedback`` is a list, each call's outcome is appended to it for the
    model's next round: a diagnosis result, a new file, or the error.
    """
    changed = None
    errors = []

    def note(name, **entry):
        if feedback is not None:
            feedback.append({'tool': name, **entry})

    for call in calls:
        if not isinstance(call, dict) or not isinstance(call.get('name'), str) or not call['name']:
            errors.append('a tool call had no name')
            note(None, ok=False, error='a tool call had no name')
            continue
        name = call['name']
        try:
            outcome = session.skill_session.run(name, call.get('arguments'))
        except Exception:
            logger.exception('repair tool %s failed', name)
            errors.append(f'{safe_text(name, 60)} failed.')
            note(name, ok=False, error='the tool failed')
            continue
        failure = _tool_failure(outcome)
        if failure:
            errors.append(failure)
            note(name, ok=False, error=failure)
            continue
        result = outcome.get('result') if isinstance(outcome, dict) else None
        if name in _diagnosis_tools():
            note(name, ok=True, result=result)
        new_mesh = result.get('new_mesh') if isinstance(result, dict) else None
        if not new_mesh:
            continue
        try:
            path = session.skill_session.path(str(new_mesh))
        except Exception:
            logger.exception('repair tool %s named an unusable file', name)
            errors.append(f'{safe_text(name, 60)} named a file outside the repair workspace.')
            continue
        if _same_path(path, session.original_file):
            errors.append(f'{name} targeted the original file, which was left unchanged')
            continue
        new_bytes = _file_bytes(path)
        if new_bytes is None or new_bytes == _file_bytes(session.current_file):
            if not _same_path(path, session.current_file):
                path.unlink(missing_ok=True)
            errors.append(f'{name} did not change the mesh')
            continue
        session.current_file = path
        changed = str(new_mesh).replace(chr(92), "/")
        note(name, ok=True, new_mesh=changed)
    return changed, errors


def _duration(seconds) -> str:
    """'2 h 10 min' or '45 min' for a slicer estimate in seconds."""
    minutes = max(0, int(round(float(seconds) / 60.0)))
    hours, minutes = divmod(minutes, 60)
    return f'{hours} h {minutes} min' if hours else f'{minutes} min'


def _estimate(probe) -> str | None:
    """'2 h 10 min and 48 g' from a slice_probe result, or None without either number."""
    parts = []
    if probe.get('time_s') is not None:
        parts.append(_duration(probe['time_s']))
    if probe.get('grams') is not None:
        parts.append(f"{float(probe['grams']):.0f} g")
    return ' and '.join(parts) or None


def _relative(session: FixSession, path: Path) -> str:
    return Path(path).resolve().relative_to(session.skill_session.workspace).as_posix()


def check_repair(session: FixSession) -> str:
    """Check the session's current copy after a repair, in code (#1777, #1778).

    The copy passes when it is one watertight body, the clearance check finds
    no risky underside and, when the session can slice, the slicer has no
    warning that the original did not already have. The original and the copy
    are both sliced with the printer's current profile, so the reply can also
    say what the repair did to the slicer's time and filament estimate. A
    check that cannot run is a failure, never a pass. When the original
    cannot be sliced there is no baseline: every warning on the copy counts
    as new, and a clean copy is reported as not compared, never as passed.
    """
    skill = session.skill_session
    copy = _relative(session, session.current_file)
    problems: list[str] = []

    def result(name, mesh):
        outcome = skill.run(name, {'mesh': mesh})
        failure = _tool_failure(outcome)
        return (None, failure) if failure else (outcome.get('result') or {}, None)

    bodies, failure = result('bodies', copy)
    if failure:
        problems.append('the body count could not be measured')
    elif bodies.get('count') != 1:
        problems.append(f"the copy has {bodies.get('count')} separate bodies")
    tight, failure = result('watertight', copy)
    if failure:
        problems.append('the watertight check could not run')
    elif not tight.get('watertight'):
        problems.append('the copy is not watertight')
    clearance, failure = result('clearance_report', copy)
    if failure:
        problems.append('the clearance check could not run')
    elif clearance.get('risky'):
        problems.append('the clearance check still flags an underside')

    estimate = None
    no_baseline = None
    if getattr(skill, 'slicer', None) is None:
        sliced_note = 'It was not resliced here; normal intake slices it when you accept.'
    else:
        sliced_note = ''
        after, failure = result('slice_probe', copy)
        if failure:
            problems.append(f'the slicer could not slice the copy ({failure.rstrip(".")})')
        else:
            before, before_failure = result('slice_probe', _relative(session, session.original_file))
            if before_failure:
                # Nothing to compare against: the copy cannot pass, and every
                # warning it has counts as new (#2106 review).
                no_baseline = before_failure.rstrip('.')
            known = set((before or {}).get('warnings') or [])
            new = [w for w in after.get('warnings') or [] if w not in known]
            if new:
                shown = '; '.join(safe_text(w, 200).rstrip('.') for w in new[:2])
                more = f' and {len(new) - 2} more' if len(new) > 2 else ''
                label = 'a new warning' if len(new) == 1 else 'new warnings'
                problems.append(f'the slicer has {label}: {shown}{more}')
            now = _estimate(after)
            was = None if before_failure else _estimate(before)
            if now and was and now != was:
                estimate = f'The slicer estimates {now}, was {was}.'
            elif now:
                estimate = f'The slicer estimates {now}.'
    if problems:
        lead = 'Check after the repair: not passed, because ' + ', and '.join(problems) + '.'
    elif no_baseline:
        lead = ('Check after the repair: not compared. The copy is one watertight body, has no '
                'risky clearance and slices with no warnings, but the original could not be '
                f'sliced ({no_baseline}), so there is nothing to compare it with.')
    elif sliced_note:
        lead = ('Check after the repair: one watertight body and no risky clearance. '
                + sliced_note)
        sliced_note = ''
    else:
        lead = ('Check after the repair: passed. One watertight body, no new slicer warnings '
                'and no risky clearance.')
    return ' '.join(part for part in (lead, estimate, sliced_note) if part)


def _atomic_json(path: Path, job: dict) -> None:
    """Write JSON via a temp file in the same directory, then ``os.replace``."""
    payload = json.dumps(job, indent=2) + '\n'
    tmp = path.with_name(f'.{path.name}.{os.getpid()}.{time.monotonic_ns()}.tmp')
    try:
        tmp.write_text(payload, encoding='utf-8')
        os.replace(tmp, path)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise


def _repoint_job(session: FixSession) -> None:
    """Point JOB.json's model file at the fixed copy. The original bytes stay put.

    The intake field is ``downloaded_file`` (see ``jobs.store.write_job`` and
    the intake that records the downloaded model). A matching row in
    ``selected_sources`` is updated the same way. The write is atomic.
    """
    from print_handy.jobs.store import write_job

    path = Path(session.job_path)
    job = json.loads(path.read_text(encoding='utf-8'))
    if not isinstance(job, dict):
        raise ValueError('the job record is not an object')
    new_file = Path(session.current_file).resolve()
    original = Path(session.original_file).resolve()
    if new_file == original or not new_file.is_file():
        raise ValueError('there is no fixed file to point the job at')
    job['downloaded_file'] = str(new_file)
    rows = job.get('selected_sources')
    if isinstance(rows, list):
        for row in rows:
            if not isinstance(row, dict) or not row.get('downloaded_file'):
                continue
            try:
                same = Path(row['downloaded_file']).resolve() == original
            except OSError:
                same = False
            if same:
                row['downloaded_file'] = str(new_file)
    if path.name == 'JOB.json':
        write_job(path.parent, job)
    else:
        _atomic_json(path, job)
    written = json.loads(path.read_text(encoding='utf-8'))
    got = written.get('downloaded_file') if isinstance(written, dict) else None
    if not got or Path(got).resolve() != new_file:
        raise ValueError('the job file was not updated')


def _accept(session: FixSession, *, resume_intake=None, check=None) -> dict[str, Any]:
    """Accept only after the normal verified intake flow has completed."""
    if _same_path(session.current_file, session.original_file) or not Path(session.current_file).is_file():
        reply = 'There is no fixed file to accept and the original is unchanged.'
        return _remember(session, reply)
    if resume_intake is None:
        return _remember(session, 'The fixed file is ready, but normal intake has not run. '
                         'Use the chat acceptance flow to verify and re-slice it. '
                         'The job has not changed.')
    try:
        from print_handy.core.intake_resources import check_source
        (check or check_source)(session.current_file)
        if not resume_intake(session):
            return _remember(session, 'Normal intake did not complete; the fixed file was not accepted.')
        _repoint_job(session)
    except Exception:
        logger.exception('normal intake or the job update failed for an AI fix session')
        reply = 'The normal intake or job update failed. The fixed file was not accepted.'
        return _remember(session, reply)
    msg = end_session(session, 'accept')
    return _remember(session, msg, accepted=True, cancelled=False)


def _completion(completion) -> tuple[str, list]:
    """``ai_complete`` returns ``content`` and ``tool_calls`` of ``{name, arguments}``."""
    if not isinstance(completion, dict):
        raise ValueError('ai_complete did not return an object')
    calls = completion.get('tool_calls') or []
    if not isinstance(calls, list):
        raise ValueError('tool_calls must be a list')
    return str(completion.get('content') or ''), calls


def process_turn(session: FixSession, user_message: str, *, ai_complete,
                 resume_intake=None, locked: bool = False, check=None) -> dict[str, Any]:
    """Run one fix-session turn.

    Contract for the model call::

        ai_complete(session, user_message, tools) -> dict

    ``tools`` is the print-repair function schemas (``TOOLS`` / ``openai_tools``).
    The dict has ``content`` (str) and ``tool_calls`` (a list of
    ``{"name", "arguments"}``). Each call is ``session.skill_session.run``.
    A tool result that is not ok is reported as a repair that did not change
    the file. A result that is ok and carries ``new_mesh`` becomes
    ``current_file`` (resolved inside the skill workspace) and is named in
    the reply.

    A turn may take up to ``MAX_TOOL_ROUNDS`` model calls. When every call of
    a round names a read-only diagnosis tool, the plan and the tool results
    are kept on ``session.rounds`` and the model is called again, so it plans
    a repair from what the scans measured (#1777). A round with a repair, or
    with no tool calls, ends the turn. The results are then kept in
    ``session.history`` with the role ``tool`` for later turns. If ``ai_complete`` raises, the reply says the repair step
    failed and the original file is unchanged.

    Accept (``accept`` only) repoints the job only when ``current_file`` is a
    different file and the job record was written. Otherwise the session stays
    open and nothing is called accepted.

    Turns and acceptance for one session run one at a time under ``session.lock``.
    A caller that already holds the lock (the chat acceptance, which keeps it across
    intake) passes ``locked=True``. Otherwise the lock is never waited on: this
    runs on a shared worker thread, so a turn that finds the lock held returns
    ``BUSY_REPLY`` (with ``busy`` true) at once and changes nothing.

    ``check`` replaces ``check_source`` for an accept. The chat acceptance runs that
    whole-model check in a thread under the held lock, and passes its verdict here.
    """
    if locked:
        return _process_turn_locked(session, user_message, ai_complete=ai_complete,
                                    resume_intake=resume_intake, check=check)
    if not session.lock.acquire(blocking=False):
        return {'reply': BUSY_REPLY, 'accepted': False, 'cancelled': False, 'busy': True}
    try:
        return _process_turn_locked(session, user_message, ai_complete=ai_complete,
                                    resume_intake=resume_intake, check=check)
    finally:
        session.lock.release()


def _process_turn_locked(session: FixSession, user_message: str, *, ai_complete,
                         resume_intake=None, check=None) -> dict[str, Any]:
    """The body of ``process_turn``; the caller holds ``session.lock``."""
    if session.accepted or session.cancelled:
        # A turn that waited on the lock while the session ended must not touch
        # current_file or the job.
        return {'reply': 'This repair session already ended; nothing was changed.',
                'accepted': False, 'cancelled': session.cancelled}
    session.history.append({'role': 'user', 'content': user_message, 'ts': time.time()})
    low = user_message.lower().strip()
    if low in _ACCEPT:
        return _accept(session, resume_intake=resume_intake, check=check)
    if low in _CANCEL:
        msg = end_session(session, 'cancel')
        return _remember(session, msg, accepted=False, cancelled=True)

    if session.skill_session is None:
        reply = 'Skill tools unavailable. Session can only accept or cancel.'
        return _remember(session, reply)

    session.rounds = []
    changed, errors, content = None, [], ''
    try:
        schemas = _tool_schemas(session)
        for _round in range(MAX_TOOL_ROUNDS):
            completion = ai_complete(session, user_message, schemas)
            content, calls = _completion(completion)
            feedback: list[dict] = []
            round_changed, errors = _run_tool_calls(session, calls, feedback)
            changed = round_changed or changed
            if not _only_diagnosis(calls):
                break
            # Only scans ran: the model reads what they found and plans again.
            session.rounds.append((json.dumps({'content': content, 'tool_calls': calls},
                                              default=str), _feedback_text(feedback)))
    except Exception:
        logger.exception('AI fix step failed')
        session.rounds = []
        reply = 'The repair step failed and the original file is unchanged.'
        return _remember(session, reply)
    # What the scans found stays in the conversation for later turns ("add the
    # gusset under that shelf"). It is recorded after the user's message, so
    # the model call above saw this turn's message last.
    for _plan, results in session.rounds:
        session.history.append({'role': 'tool', 'content': results, 'ts': time.time()})
    session.rounds = []

    content = safe_text(content)
    check = ''
    if changed:
        try:
            check = check_repair(session)
        except Exception:
            logger.exception('the check after a repair failed')
            check = 'Check after the repair: not passed, because the check could not run.'
    if errors and _same_path(session.current_file, session.original_file):
        reply = 'The repair did not change the file. ' + ' '.join(errors)
    elif errors and changed:
        reply = f'The repaired file is {changed}. ' + ' '.join(errors)
    elif changed:
        lead = f'{content.strip()} ' if content.strip() else ''
        reply = f'{lead}The repaired file is {changed}.'
    elif content.strip():
        reply = f'{content.strip()} The original file is unchanged.'
    else:
        reply = 'No repair was applied. The original file is unchanged.'
    if check:
        reply = f'{reply} {check}'
    return _remember(session, reply)
