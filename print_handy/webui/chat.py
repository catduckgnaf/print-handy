"""The Web UI chat page: the bot, in the browser.

Renders the web chat service's transcript (operator messages, bot
replies, button questions) and the forms that feed it: a message
form (``POST /chat``), an upload-a-part-to-edit form
(``POST /chat/upload``, #1721), and, while a question is open, one
button per choice (``POST /chat/choice``). While a bot reply is pending the page
refreshes itself every few seconds, because replies arrive
asynchronously — a sliced print's confirmation question appears here
the same way it would in Discord — but an idle page never reloads, so
a half-typed message survives.

Everything the operator says goes to :class:`print_handy.bot.web.
WebChatService`, which runs it through ``BotCore.process``: this page
never slices, prints or approves anything itself. A choice button here
is the prompt's own button, resolved through the adapter with the
prompt's own approval rules.
"""
from __future__ import annotations

from . import transcript
from . import shell

_esc = shell._esc
REFRESH_SECONDS = 3
WORKING_TEXT = "Working on it…"
POLL_FAST_MS = 600     # poll interval right after a message is sent
POLL_SLOW_MS = 3000    # the interval it backs off to while the turn keeps running
# Scroll the newest row into view: the last open question, else the last
# message. The log is one tall element, so scrolling the log itself
# showed the oldest messages of a long thread (#1771).
SCROLL_NEWEST = ("var t=document.getElementById('live-region');t=t&&t.lastElementChild;"
                 "if(t&&t.matches('.chat-log')){t=t.lastElementChild;}"
                 "if(t){t.scrollIntoView();}")
# Patch the transcript in place. Only numbers come back from the state
# route; the fragment is HTML this server already escaped. The composer
# stays outside #live-region, so typed text and focus survive a reply.
# No full-page refresh: that wiped the box (#1763).
POLL_SCRIPT = (
    "<script>(function(){var seq=__SEQ__,wait=" + str(POLL_FAST_MS) + ";"
    "function apply(html){var doc=new DOMParser().parseFromString(html,'text/html');"
    "var next=doc.getElementById('live-region');var cur=document.getElementById('live-region');"
    "if(next&&cur){cur.replaceWith(document.importNode(next,true));}}"
    "function pull(){fetch('/chat/live',{credentials:'same-origin',cache:'no-store'})"
    ".then(function(r){return r.text();}).then(apply).catch(function(){});}"
    "function tick(){fetch('/chat/state',{credentials:'same-origin',cache:'no-store'})"
    ".then(function(r){return r.ok?r.json():null;}).then(function(s){"
    "if(!s){setTimeout(tick," + str(POLL_SLOW_MS) + ");return;}"
    "if(s.seq!==seq){seq=s.seq;pull();}"
    "if(!s.pending){return;}"
    "wait=Math.min(wait*1.5," + str(POLL_SLOW_MS) + ");setTimeout(tick,wait);})"
    ".catch(function(){setTimeout(tick," + str(POLL_SLOW_MS) + ");});}"
    "try{var es=new EventSource('/api/v1/events?since=__EVSEQ__');"
    "es.addEventListener('chat',function(){tick();});"
    "es.addEventListener('resync',function(){pull();});}catch(e){}"
    "setTimeout(tick,wait);})();</script>")


def poll_script(seq, state_path="/chat/state"):
    """The in-place transcript poll. ``state_path`` is kept for callers
    that still pass it; the chat fragment is always ``/chat/live``."""
    del state_path
    from .api_v1 import current_seq
    return (POLL_SCRIPT.replace("__SEQ__", str(int(seq)))
            .replace("__EVSEQ__", str(int(current_seq()))))


def _open_prompts(service):
    """Every open question the page should give buttons, oldest first."""
    if service is None:
        return []
    many = getattr(service, "open_prompts", None)
    if callable(many):
        return [row for row in (many() or []) if row]
    one = service.open_prompt()
    return [one] if one else []


def _pending(service):
    """True while this scope's turn runs and no question of its own waits.

    A shared alert is open for every session, so it never means this
    session's reply is waiting on the operator: counting it stopped the
    poll and hid the reply until a manual reload (#1763)."""
    if service is None or not service.busy():
        return False
    own = getattr(service, "own_prompts", None)
    return not (own() if callable(own) else _open_prompts(service))


def render_live_region(service, *, form_token):
    """The transcript and any open questions. Not the composer."""
    prompts = _open_prompts(service)
    pending = _pending(service)
    entries = service.entries() if service is not None else []
    log = transcript.render_log(
        entries, open_prompt=prompts[-1] if prompts else None, working=pending,
        empty="<p>Nothing here yet. Paste a model link, or describe something "
              "to design. Chat does everything the Discord bot "
              "does, including printing, through the same confirmation questions.</p>")
    questions = "".join(
        transcript.render_prompt(prompt, action="/chat/choice", form_token=form_token)
        for prompt in prompts)
    return f'<div id="live-region">{log}{questions}</div>'


def chat_state(service):
    """GET /chat/state: the newest transcript entry and whether a reply is pending.

    The page's poll compares these with what it rendered and reloads on a
    change. No message text is returned. ``service`` None (chat off) reads
    as nothing pending.
    """
    if service is None:
        return {"seq": 0, "pending": False}
    entries = service.entries()
    return {"seq": entries[-1]["seq"] if entries else 0,
            "pending": _pending(service)}


def render_chat_disabled_page(*, theme=shell.DEFAULT_THEME, nav=None):
    """The GET /chat page while [webui] chat_enabled is false.

    No service exists behind this page — the server never builds one
    while the switch is off — so there is no transcript and no form,
    just the state and the way back on.
    """
    body = ('<p>Web chat is turned off. The chat page is disabled by the '
            '<code>webui.chat_enabled</code> setting, so the bot is not '
            'running here and no message can be sent.</p>'
            '<p>To turn it on, set <strong>Web chat</strong> on in Settings '
            '(or <code>webui.chat_enabled</code> / '
            '<code>PRINT_HANDY__WEBUI__CHAT_ENABLED</code> to '
            '<code>true</code>) and restart Print Handy.</p>')
    return shell.page("chat", body, path="/chat", theme=theme,
                      heading="Chat", nav=nav)


# Slash commands another page may hand the chat as a starting message
# (``/chat?text=...``). The text is only typed into the box, never sent:
# the operator still presses Send, so a link cannot start a flow.
PREFILL_COMMANDS = ("/nozzle change",)


def prefill_text(raw):
    """The allowed prefill for a ``text`` query value, or ""."""
    text = " ".join(str(raw or "").split())
    return text if text in PREFILL_COMMANDS else ""


def _conversation_list(conversations, form_token):
    """New chat and the saved conversations. Empty when the caller has none."""
    if not conversations:
        return ""
    bits = ['<nav class="chat-list" aria-label="Conversations">']
    bits.append(
        '<form method="post" action="/chat/conversations" class="inline">'
        f'<input type="hidden" name="_csrf" value="{_esc(form_token)}">'
        '<button type="submit" name="conv" value="new" class="secondary">New chat</button></form>')
    for row in conversations:
        title = row.get("title") or "Chat"
        conv = row.get("id") or "main"
        current = " aria-current=\"true\"" if row.get("current") else ""
        bits.append(
            '<form method="post" action="/chat/conversations" class="inline">'
            f'<input type="hidden" name="_csrf" value="{_esc(form_token)}">'
            f'<button type="submit" name="conv" value="{_esc(conv)}"{current}>'
            f'{_esc(title)}</button></form>')
    bits.append('<a class="button secondary" href="/chat/clear">Clear chat history</a>')
    bits.append("</nav>")
    return "".join(bits)


def render_clear_history_page(conversations, *, form_token, error=None,
                              theme=shell.DEFAULT_THEME, nav=None):
    """The GET /chat/clear page: what goes, what stays, and one Delete button."""
    titles = "".join(f"<li>{_esc(row.get('title') or 'Chat')}</li>" for row in conversations)
    body = ((f'<p class="error">{_esc(error)}</p>' if error else "")
            + "<p>This deletes every message in these conversations from this browser's "
              "chat. It cannot be undone.</p>"
            + f"<ul>{titles}</ul>"
            + "<p>Designs, print history, sliced files, uploads and other browsers' chats "
              "stay. Print posts that every browser sees stay until Print Handy restarts.</p>"
              '<form method="post" action="/chat/clear" class="inline">'
              f'<input type="hidden" name="_csrf" value="{_esc(form_token)}">'
              '<input type="hidden" name="confirm" value="yes">'
              '<button type="submit" class="danger">Delete chat history</button></form> '
              '<a class="button secondary" href="/chat">Keep it</a>')
    return shell.page("chat", body, path="/chat", theme=theme,
                      heading="Clear chat history", nav=nav)


def render_chat_page(service, *, form_token, notice=None, error=None,
                     theme=shell.DEFAULT_THEME, nav=None, prefill="",
                     ask_ai_default=False, active_design=None, conversations=None):
    """The GET /chat page for a WebChatService.

    The AI lane is selected by server configuration, not a per-message
    checkbox. Deterministic commands and print confirmations continue
    through the normal bot pipeline."""
    # The refresh exists so asynchronously arriving replies show up,
    # but a timed reload also wipes a half-typed message. It is emitted
    # only while a reply is actually pending — the bot is mid-turn and
    # no question is waiting on the operator (an open question is
    # already rendered; the page can sit still for the answer).
    prompts = _open_prompts(service)
    pending = _pending(service)
    entries = service.entries()
    parts = []
    if notice:
        parts.append(f'<p class="notice">{_esc(notice)}</p>')
    if error:
        parts.append(f'<p class="error">{_esc(error)}</p>')
    if active_design is not None:
        from . import designs as designs_module
        return designs_module.render_designs_page(
            designs_module.catalog_rows(active_design["data"]),
            theme=theme, nav=nav, workshop=active_design["workshop"],
            form_token=form_token, notice=notice, error=error, route="/chat")
    parts.append(render_live_region(service, form_token=form_token))
    if pending:
        parts.append(f'<noscript><meta http-equiv="refresh" content="{REFRESH_SECONDS}"></noscript>')
    if pending or prompts:
        seq = entries[-1]["seq"] if entries else 0
        parts.append(poll_script(seq))
    parts.append(
        '<form method="post" action="/chat" class="chat-composer">'
        f'<input type="hidden" name="_csrf" value="{_esc(form_token)}">'
        '<div class="field"><label for="c-text">Message</label>'
        '<input id="c-text" name="text" autocomplete="off" '
        + (f'value="{_esc(prefill_text(prefill))}" autofocus ' if prefill_text(prefill) else "")
        + 'placeholder="A model link, or describe a design"></div>'
        '<button type="submit" class="accent">Send</button></form>')
    parts.append(_conversation_list(conversations, form_token))
    # Attaching a model here starts a print intake, the same submit a
    # file dropped in chat uses. Editing a part is the other form.
    parts.append(
        '<form method="post" action="/chat/attach" '
        'enctype="multipart/form-data" class="chat-attach">'
        f'<input type="hidden" name="_csrf" value="{_esc(form_token)}">'
        '<div class="field"><label for="c-attach">Attach a model to print '
        '(.stl or .3mf)</label>'
        '<input id="c-attach" type="file" name="file" accept=".stl,.3mf"></div>'
        '<button type="submit">Start print intake</button></form>')
    # Upload a part to edit it (#1721): the file rides a /print-design
    # message into this chat, the same edit a dropped file starts on
    # Discord. The change is optional — with none, the part is shown as
    # it is and the next message here makes the change. (Uploading a
    # file to print it, without editing, stays on the Upload and
    # Workflow pages.)
    parts.append(
        '<form method="post" action="/chat/upload" '
        'enctype="multipart/form-data" class="chat-upload">'
        f'<input type="hidden" name="_csrf" value="{_esc(form_token)}">'
        '<div class="field"><label for="c-file">Upload a part to edit '
        '(.stl, .3mf or .scad)</label>'
        '<input id="c-file" type="file" name="file" '
        'accept=".stl,.3mf,.scad"></div>'
        '<div class="field"><label for="c-change">Change to make '
        '(optional)</label>'
        '<input id="c-change" name="change" autocomplete="off" '
        'placeholder="make it 5 mm taller"></div>'
        '<button type="submit" class="accent">Upload and edit</button></form>')
    # Last, once the forms below the thread exist: run earlier, the scroll
    # stopped short and left the newest message under the pinned composer.
    parts.append("<script>" + SCROLL_NEWEST + "</script>")
    return shell.page("chat", "".join(parts), path="/chat", theme=theme,
                      heading="Chat", nav=nav)


__all__ = ["REFRESH_SECONDS", "chat_state", "poll_script", "render_chat_disabled_page",
           "render_chat_page", "render_clear_history_page", "render_live_region"]
