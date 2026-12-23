"""The chat-platform interface the standalone bot core runs against (#164).

Handlers and ``BotCore`` talk to a platform only through this surface, so a new
chat service is one new implementation, not a fork of the intake, slicing or
print-control code:

* ``send(chat_id, content, reply_to=None, metadata=None)`` — post text. A
  ``MEDIA:/path`` marker in ``content`` becomes a file attachment, the
  convention every caller already uses.
* ``send_clarify(chat_id, question, choices, clarify_id, session_key,
  metadata=None)`` — ask a question with choices. Platforms with buttons
  render them; platforms without fall back to a numbered list that the
  typed-answer path resolves.
* ``answer_typed(session_key, text, user_id=None)`` — a typed reply to the open question
  of that session.
* ``close_prompt(clarify_id, note)`` — edit/close a prompt once answered.
* ``is_allowed_id(user_id)`` — may this user act at all?

Prompt bookkeeping is shared: choices resolve through the platform-neutral
registry in ``print_handy.core.prompts`` under ``pbq:<clarify_id>:<index>``
ids, so no platform code touches intake state directly.

Per-platform limits live on the adapter as class attributes: ``name``,
``message_limit``, ``upload_max_bytes``, ``supports_buttons``,
``max_buttons`` and ``supports_live_stream``. Callers that chunk text or
size an upload read them from the platform instead of hard-coding one
service's numbers.

Discord is the first implementation (``print_handy.bot.adapter``),
Telegram the second (``print_handy.bot.telegram``) and Matrix the third
(``print_handy.bot.matrix``: numbered-list prompts, no buttons, pure bot).

Adding a platform: implement the methods above in a new module under
``print_handy/bot/`` (its adapter class is named ``StandaloneAdapter``,
like the Discord one), give it a client that turns service events into
``runtime.make_source`` / ``runtime.make_event`` values and button presses
(or typed answers) into registry resolutions, register its name in
``KNOWN_PLATFORMS`` and its module in ``platform_module``, add its
settings section, and drive it with a fake in ``tests/bot/`` — no handler
or core change should be needed.
"""
from __future__ import annotations

import contextlib
import logging
import threading
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

from ..core import prompts

logger = logging.getLogger(__name__)

CUSTOM_PREFIX = "pbq:"

# Every platform name a config may name. Implementations register below as
# their stage of #164 lands; a known-but-unimplemented name is a clear
# settings/startup error, never a silent Discord fallback.
KNOWN_PLATFORMS = ("discord", "telegram", "matrix")


@dataclass
class SendResult:
    success: bool
    message_id: str | None = None
    error: str | None = None


def custom_id(clarify_id, index):
    return f"{CUSTOM_PREFIX}{clarify_id}:{index}"


def parse_custom_id(value):
    """(clarify_id, index) for a prompt button, else None."""
    value = str(value or "")
    if not value.startswith(CUSTOM_PREFIX):
        return None
    cid, _, index = value[len(CUSTOM_PREFIX):].rpartition(":")
    if not cid or not index.isdigit():
        return None
    return cid, int(index)


def _prompts_guard(adapter):
    """The adapter's prompts lock, or a no-op context when the adapter
    object predates it (built without __init__, as some tests do — the
    same rule as the Web UI's _chat_lock)."""
    lock = getattr(adapter, "_prompts_lock", None)
    return lock if lock is not None else contextlib.nullcontext()


def answered_note(text):
    """The "Answered by message" line left on a prompt a typed reply closed.

    A long unbroken string may be a pasted login token, so it is never echoed back.
    """
    shown = str(text)[:100]
    if len(shown) >= 20 and not any(c.isspace() for c in shown):
        return "Answered by message."
    return f"Answered by message: {shown}"


def describe_access(allowed_count, denied_count, channel_open):
    """The one-line access mode every surface reports (#386).

    ``channel_open`` means an empty allow list lets everyone in the print
    channel act (the channel is the boundary); otherwise an empty list
    refuses everyone. A deny list subtracts in every mode and is named so
    a startup log never hides that someone is excluded.
    """
    if channel_open:
        # Latched open wins over the count: the allowed set may still hold
        # the approval user, who is unioned in for action in every mode.
        text = "channel (everyone)"
    elif allowed_count:
        text = f"whitelist ({allowed_count} user{'s' if allowed_count != 1 else ''})"
    else:
        text = "none (no users allowed)"
    if denied_count:
        text += f", {denied_count} denied"
    return text


def platform_module(name):
    """The module implementing platform ``name``, or None when its stage has not landed."""
    if name == "discord":
        from . import adapter
        return adapter
    if name == "telegram":
        from . import telegram
        return telegram
    if name == "matrix":
        from . import matrix
        return matrix
    return None


def library_status(name):
    """(label, available, version-or-detail) for the platform's client library.

    Reported by the offline ``check`` command so the check itself never has
    to import a platform library directly. Stdlib-only platforms report
    themselves available with no library row needed.
    """
    if name == "discord":
        return platform_module(name).library_status()
    module = platform_module(name)
    if module is None:
        return (str(name), False, f"platform {name!r} is not implemented yet")
    return (str(name), True, "standard library client")


@runtime_checkable
class ChatPlatform(Protocol):
    """The operations the bot core needs from a chat service. See the module docstring."""

    name: str
    message_limit: int
    upload_max_bytes: int | None
    supports_buttons: bool
    max_buttons: int
    supports_live_stream: bool
    polls_serially: bool

    async def send(self, chat_id, content, reply_to=None, metadata=None) -> SendResult: ...
    async def send_clarify(self, chat_id, question, choices, clarify_id, session_key,
                           metadata=None) -> SendResult: ...
    async def answer_typed(self, session_key, text, user_id=None) -> bool: ...
    async def close_prompt(self, clarify_id, note) -> None: ...
    def is_allowed_id(self, user_id) -> bool: ...


class BasePlatformAdapter:
    """Shared prompt and allow-list behaviour for platform adapters.

    A concrete adapter only delivers: ``send``, ``send_clarify`` (recording
    the prompt row with ``_record_prompt``) and ``close_prompt`` (editing
    the service-side message so an answered question stops offering its
    choices). Who may act, which prompt is open for a session, typed
    answers and choice resolution behave the same on every platform.
    """

    name = "platform"
    message_limit = 2000
    upload_max_bytes: int | None = None
    supports_buttons = False
    max_buttons = 0
    # Pure-bot platforms set this False: BotCore then never calls the LLM
    # fallback for them, even when [llm] is configured (#164 stage 2, #73).
    uses_llm = True
    # Live camera viewing (#311) is a Discord Activity: only the Discord
    # adapter reports True. Other platforms expose no /print-live command,
    # no stub and no config surface for it.
    supports_live_stream = False
    # The client drives messages from a serial polling loop (Telegram
    # getUpdates, Matrix /sync): each update is awaited before the next is
    # fetched, so a long wait inside message handling starves the loop that
    # must deliver the answer to an open prompt. BotCore reads this to run
    # the did-you-mean prompt's wait in a background task (P1-109).
    # Event-driven clients (Discord) leave it False.
    polls_serially = False
    # Access model (#386): on a platform whose adapter sets this, the print
    # channel is the access boundary — with no allow list configured, anyone
    # who can post in the channel may use the bot, and the allow/deny lists
    # are opt-in refinements. Platforms that leave it False keep the strict
    # list-only rule (an empty list refuses everyone).
    channel_is_boundary = False

    def __init__(self, allowed, *, denied=(), approver=None, approve_all=False, registry=prompts):
        # The mode latches on the raw allow list BEFORE the approver is
        # unioned in: an operator who sets only an approval user has not
        # opted into a whitelist, so channel mode must still apply (#386).
        # Latched at construction, too: a runtime mutation of ``allowed``
        # (tests do this) must not silently flip the mode either way.
        self.channel_open = bool(self.channel_is_boundary and not {str(u) for u in allowed})
        # The approver is ALSO kept apart from the allowed set (P1-93): being
        # allowed to act and being allowed to approve a print are separate
        # checks, and an open channel must not blur them.
        # ``approver`` is one ID or several (an iterable); ``approve_all``
        # lifts the approver restriction so anyone allowed to act may approve.
        if isinstance(approver, (str, int)):
            approver = [approver]
        self.approvers = {str(a) for a in (approver or ()) if str(a)}
        self.approve_all = bool(approve_all)
        self.allowed = {str(u) for u in allowed}
        self.allowed.update(self.approvers)
        self.denied = {str(u) for u in denied}
        self.registry = registry
        self._prompts: dict[str, dict[str, Any]] = {}
        # Guards _prompts: adapters record and close prompts on the bot
        # event-loop thread while another thread may snapshot them (the
        # Web UI renders the open prompt on a request thread). Every
        # mutation and every snapshot takes this lock; single dict reads
        # and writes are not enough once a reader iterates.
        self._prompts_lock = threading.Lock()

    # ------------------------------------------------------------------ who may act

    def is_allowed_id(self, user_id):
        """May this user act? Deny beats everything; an open channel admits
        everyone else; a closed one admits only the allowed set (which
        includes the approver) — an empty set there refuses everyone."""
        uid = str(user_id or "")
        if not uid or uid in self.denied:
            return False
        if self.channel_open:
            return True
        return uid in self.allowed

    def refusal_reason(self, user_id):
        """Why ``user_id`` may not act, in log words, or None when they may."""
        uid = str(user_id or "")
        if uid and uid in self.denied:
            return "user is on the denied list"
        if not self.is_allowed_id(uid):
            return "user is not on the allowed list"
        return None

    def may_approve_id(self, user_id):
        """May this user approve a print (P1-93)? Separate from acting: when
        approval users are configured, only they approve — however open the
        channel is for intake — unless ``approve_all`` is on, which lets anyone
        allowed to act approve. With none configured, approval follows the
        general check, as before. Deny beats everything, as everywhere."""
        uid = str(user_id or "")
        if not uid or uid in self.denied:
            return False
        if self.approve_all or not self.approvers:
            return self.is_allowed_id(uid)
        return uid in self.approvers

    def approval_refusal_reason(self, user_id):
        """Why ``user_id`` may not approve a print, in log words, or None."""
        uid = str(user_id or "")
        if uid and uid in self.denied:
            return "user is on the denied list"
        if not self.is_allowed_id(uid):
            return "user is not on the allowed list"
        if not self.may_approve_id(uid):
            return "only an approval user may approve prints"
        return None

    def access_description(self):
        """The startup-log line for this adapter's access mode (#386)."""
        return describe_access(len(self.allowed), len(self.denied), self.channel_open)

    def is_allowed_user(self, uid, user=None, guild=None, channel_ids=None):
        """May this user use the bot at all? (The listener alert buttons ask this too.)"""
        if getattr(user, "bot", False):
            return False
        return self.is_allowed_id(uid)

    def authorize_press(self, interaction, kind="allowed"):
        """May this button press proceed? The one press check (#1590 item 5).

        Both ``on_interaction`` listeners call this: the Discord adapter's
        prompt clicks (``adapter.handle_click``) and the listener alert
        buttons (``bot/handlers/common.alert_button_handlers``). ``kind``
        is ``"allowed"`` (the presser may act at all) or ``"approver"``
        (the presser may also approve a print: a start, pause, resume or
        cancel press, P1-93). A bot presser is always refused, and a
        checker that raises refuses instead of guessing, exactly as the
        two hand-rolled checks did. ``guild`` and ``channel_ids`` are
        passed through to ``is_allowed_user`` as the alert-button check
        always passed them (the current implementation ignores them, so
        listener buttons have no channel binding yet).
        """
        user = getattr(interaction, "user", None)
        if getattr(user, "bot", False):
            return False
        uid = str(getattr(user, "id", "") or "")
        try:
            allowed = self.is_allowed_user(
                uid, user, guild=getattr(interaction, "guild", None),
                channel_ids={str(getattr(interaction, "channel_id", ""))})
        except Exception:
            logger.debug("press authorization check failed; refusing the button", exc_info=True)
            return False
        if not allowed:
            return False
        if kind == "allowed":
            return True
        if kind == "approver":
            try:
                return bool(self.may_approve_id(uid))
            except Exception:
                logger.exception("approver check failed; refusing the button")
                return False
        return False

    # ------------------------------------------------------------------ working signal

    async def signal_working(self, chat_id, metadata=None):
        """Show the chat that the bot is working on a message (typing indicator).

        Best effort and cosmetic: BotCore fires it in the background for
        an accepted message and ignores any failure. Platforms without
        such a signal keep this no-op.
        """
        return None

    # ------------------------------------------------------------------ prompts

    def _record_prompt(self, clarify_id, row):
        with _prompts_guard(self):
            self._prompts[str(clarify_id)] = row
            self._forget_closed()

    def _forget_closed(self):
        # The caller (_record_prompt) holds _prompts_lock.
        for cid in [c for c in self._prompts if not self.registry.is_open(c)]:
            self._prompts.pop(cid, None)

    def prompts_snapshot(self):
        """[(clarify_id, row), ...] for the recorded prompts, oldest first.

        A copy taken under _prompts_lock, so a caller on any thread can
        iterate it while the bot loop records or closes prompts: building
        the list from the live dict instead can raise RuntimeError
        ("dictionary changed size during iteration") mid-snapshot.
        """
        with _prompts_guard(self):
            return list(self._prompts.items())

    def open_prompt(self, session_key):
        """The newest open button question asked under ``session_key``, else None."""
        cids = [cid for cid, _row in self.prompts_snapshot()]
        # The registry key is the live chat session (who asked, where); send_clarify's key names the flow.
        hits = [cid for cid in cids if self.registry.session_key(cid) == str(session_key)]
        if hits:
            return hits[-1]
        # Shared channels (#536): a decided intake registers its questions
        # under '<session key>:printer:<id>'. A typed reply may follow it
        # only when exactly one printer has open questions there — with two
        # printers waiting, the reply is ambiguous and resolves nothing.
        prefix = f"{session_key}{prompts.PRINTER_KEY_SEP}"
        scoped = [(cid, str(self.registry.session_key(cid))) for cid in cids
                  if str(self.registry.session_key(cid)).startswith(prefix)]
        printers = {key[len(prefix):] for _cid, key in scoped}
        if len(printers) != 1:
            return None
        return scoped[-1][0] if scoped else None

    def typed_approval_blocked(self, session_key, user_id):
        """True when ``user_id`` typing into this session would answer a print
        approval they may not give (2.2.5 review of P1-93): a typed "yes" is
        the same decision as the button, so it takes the same check."""
        if user_id is None:
            return False
        cid = self.open_prompt(session_key)
        if cid is None or not prompts.is_approval(cid) or self.may_approve_id(user_id):
            return False
        logger.info("refused typed approval from %s user %s: %s",
                    self.name, user_id, self.approval_refusal_reason(user_id))
        return True

    def may_answer_prompt(self, user_id, clarify_id):
        """May ``user_id`` answer this ordinary prompt (#1146)? Every platform asks this.

        A prompt's buttons belong to the person who was asked: the initiator,
        or a configured approver, may press them. An approver is someone on the
        approval list itself; with no approvers configured nobody else may answer
        another person's prompt (#1373 review: the old approval fallback let any
        allowed member answer anyone's question). A prompt whose session key names
        no initiator (older flows) keeps channel access.
        """
        initiator = self._prompt_initiator(clarify_id)
        uid = str(user_id or "")
        if initiator is None or uid == initiator:
            return True
        # Stopping work in progress stays open to anyone allowed (2.3.2 review): a
        # household member must be able to stop someone else's slice or start.
        try:
            labels = self.registry.choices(clarify_id) or []
        except Exception:  # a registry that cannot list choices has no Stop prompt to exempt
            labels = []
        if list(labels) == ["Stop"]:  # prepared_intake.STOP_LABEL, the one-button progress prompt
            return True
        return bool(uid) and uid not in self.denied and uid in self.approvers

    def _prompt_initiator(self, clarify_id):
        """The user id a prompt was asked of, from its session key, else None.

        Session keys are "platform:chat:thread:user" (bot.runtime), with a
        ":printer:<id>" suffix on shared-channel prompts (#536); the user is
        the fourth segment either way. A key without one names nobody.
        """
        key = self.registry.session_key(clarify_id)
        if not key:
            return None
        parts = str(key).split(":")
        if len(parts) < 4 or not parts[3]:
            return None
        return parts[3]

    async def answer_typed(self, session_key, text, user_id=None):
        """A typed reply to the open question of this session.

        ``user_id`` is the sender; a print approval answers only to the
        approval user, and a refused reply leaves the prompt open.
        """
        if self.typed_approval_blocked(session_key, user_id):
            return False
        cid = self.open_prompt(session_key)
        if cid is None or not self.registry.resolve_gateway_clarify(cid, str(text)):
            return False
        await self.close_prompt(cid, answered_note(text))
        return True

    async def answer_choice(self, clarify_id, index, *, user_id=None, user=None, display_name=None):
        """Resolve prompt ``clarify_id`` with choice ``index``. Returns the label, else None.

        The platform-neutral half of a button press: allow check, label
        lookup and registry resolution. A concrete platform wraps this with
        its own acknowledgement (an interaction reply, a callback answer).
        """
        if user_id is not None and not self.is_allowed_user(str(user_id), user):
            return None
        if user_id is not None and prompts.is_approval(clarify_id) \
                and not self.may_approve_id(user_id):
            # A print approval is not ordinary channel access (P1-93): the
            # press resolves nothing and the prompt stays open for the
            # approval user.
            logger.info("refused approval button press from %s user %s: %s",
                        self.name, user_id, self.approval_refusal_reason(user_id))
            return None
        if user_id is not None and not prompts.is_approval(clarify_id):
            # A prompt's buttons belong to the person who was asked (#1146):
            # any other allowed user pressing them — Cancel included — would
            # answer a question meant for someone else. The initiator or an
            # approver may press; a prompt whose session key records no
            # initiator (older flows) keeps the channel-access rule above.
            if not self.may_answer_prompt(user_id, clarify_id):
                logger.info("refused button press from %s user %s: prompt %s "
                            "belongs to its initiator or an approver",
                            self.name, user_id, clarify_id)
                return None
        with _prompts_guard(self):
            row = self._prompts.get(str(clarify_id))
        labels = row["choices"] if row else (self.registry.choices(clarify_id) or [])
        if not 0 <= index < len(labels):
            return None
        if not self.registry.resolve_gateway_clarify(clarify_id, labels[index], user_id=user_id,
                                                     display_name=display_name):
            return None
        return labels[index]

    async def delete_message(self, chat_id, message_id, metadata=None):
        """Delete one chat message (best effort). True when the service accepted it.

        Used to remove a message that carried a pasted login token. The default
        deletes nothing; a platform that can, overrides it. Never raises.
        """
        return False

    async def close_prompt(self, clarify_id, note):  # pragma: no cover - overridden per platform
        """Edit or close the service-side prompt message. Default: nothing to edit."""
        with _prompts_guard(self):
            self._prompts.pop(str(clarify_id), None)
