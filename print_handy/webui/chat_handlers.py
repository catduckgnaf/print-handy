"""Web chat and workflow handlers for the Web UI (#1603 item 3).

Moved out of ``webui/server.py``: the Chat page/state/posts and the
Workflow page/state/posts/download route, including this browser's
chat-cookie scoping. ``_Handler`` keeps thin delegates with the
route-table names (and ``_chat_service``, which delegates to
``server.chat_service_for``); behavior and output are unchanged.
"""
from __future__ import annotations

import html
import logging
import re
import secrets
from http.cookies import SimpleCookie
from urllib.parse import parse_qs, urlparse

from . import chat as chat_module
from . import data as data_module
from . import design_handlers as design_handlers_module
from . import designs as designs_module
from . import shell
from . import upload as upload_module
from . import workflow as workflow_module
from .sessions import REMEMBER_TTL_S

CHAT_COOKIE = "webui_chat"
CONV_COOKIE = "webui_chat_conv"
_CHAT_COOKIE_VALUE = re.compile(r"[A-Za-z0-9_-]{32,64}")
_CONV_VALUE = re.compile(r"[0-9a-f]{8}")
TOKEN_HEADER = "X-WebUI-Token"

log = logging.getLogger(__name__)


def web_chat_enabled(handler):
    """[webui] chat_enabled, the chat page's own switch (PR #1106).

    Read from the server's settings mapping on every request, so
    the page a request gets always matches the saved configuration.
    """
    from ..bot.web import chat_enabled
    return chat_enabled(handler.server.settings_data)

def chat_page(handler, notice=None, error=None):
    data = handler.server.settings_data
    query = parse_qs(urlparse(handler.path).query)
    design_view = (query.get("view") or [""])[0] == "design"
    thread = (query.get("thread") or [""])[0]
    if design_view and thread:
        answered, missing = design_handlers_module.open_design(handler, thread)
        if answered:
            return
        error = error or missing
    if not handler._web_chat_enabled():
        # Off is a page, not an error. The design view still says why and
        # keeps the catalog: turning chat off must not hide designs already made.
        if design_view:
            handler._send(200, designs_module.render_designs_page(
                designs_module.catalog_rows(data), theme=handler._theme(),
                nav=data_module.nav_for(data),
                workshop=designs_module.workshop_model(data, None),
                form_token=handler._form_token(), notice=notice, error=error,
                route="/chat?view=design"),
                "text/html; charset=utf-8")
            return
        handler._send(200, chat_module.render_chat_disabled_page(
            theme=handler._theme(),
            nav=data_module.nav_for(data)),
            "text/html; charset=utf-8")
        return
    ft = handler._form_token()
    if design_view:
        view = handler._design_view()
        workshop = designs_module.workshop_model(data, view)
        headers = design_handlers_module._design_cookie_headers(handler)
        handler._send(200, designs_module.render_designs_page(
            designs_module.catalog_rows(data), theme=handler._theme(),
            nav=data_module.nav_for(data), workshop=workshop,
            form_token=ft, notice=notice, error=error, route="/chat?view=design"),
            "text/html; charset=utf-8", headers=headers)
        return
    if query.get("cleared") == ["1"] and not error:
        notice = notice or "Chat history deleted."
    view = handler._chat_view()
    headers = handler._chat_cookie_headers()
    prefill = (parse_qs(urlparse(handler.path).query).get("text") or [""])[0]
    browser = getattr(handler, "_chat_browser_scope", "")
    current = getattr(handler, "_chat_conv", "")
    rows = []
    lister = getattr(handler._chat_service(), "conversation_rows", None)
    if lister is not None:
        rows = lister(browser)
    conversations = [{**row, "current": (row.get("id") or "") == (current or "")}
                     for row in rows]
    handler._send(200, chat_module.render_chat_page(
        view, form_token=ft, notice=notice, error=error,
        theme=handler._theme(), prefill=prefill,
        nav=data_module.nav_for(data), conversations=conversations),
        "text/html; charset=utf-8", headers=headers)

def cookie_value(handler, name):
    raw = handler.headers.get("Cookie") or ""
    if not raw:
        return ""
    jar = SimpleCookie()
    try:
        jar.load(raw)
    except Exception:  # a malformed Cookie header carries nothing
        return ""
    morsel = jar.get(name)
    return morsel.value if morsel is not None else ""

def chat_view(handler, issue=True):
    """This browser's view of the web chat: its own transcript only.

    Web chat is one conversation per Web UI session (#1145), never a
    shared outbox. The scope is the login session when the browser
    has one; on an install with no login it is the browser's own
    chat cookie, issued here on first use (``issue``). A request
    with neither (and ``issue`` off, as for the state poll) gets a
    fresh scope that holds nothing."""
    from ..bot.web import scope_for
    secret = handler._valid_session_id()
    if not secret and handler.server.access.required and handler.headers.get(TOKEN_HEADER):
        # A header client (no cookies) signed in with the access
        # token: one conversation for the token holder. The request
        # was already authorized by that header to get here.
        secret = "\x00access-token-client"
    if not secret:
        secret = handler._cookie_value(CHAT_COOKIE)
        if not _CHAT_COOKIE_VALUE.fullmatch(secret or ""):
            secret = secrets.token_urlsafe(32)
            if issue:
                handler._new_chat_cookie = secret
    browser = scope_for(secret)
    handler._chat_browser_scope = browser
    conv = handler._cookie_value(CONV_COOKIE)
    if _CONV_VALUE.fullmatch(conv or ""):
        handler._chat_conv = conv
        return handler._chat_service().view(browser + "c" + conv)
    handler._chat_conv = ""
    return handler._chat_service().view(browser)

def chat_cookie_headers(handler):
    """The Set-Cookie header for a chat cookie issued on this request."""
    value = getattr(handler, "_new_chat_cookie", None)
    if not value:
        return []
    flags = "; Secure" if handler._cookie_secure() else ""
    return [("Set-Cookie", f"{CHAT_COOKIE}={value}; HttpOnly; SameSite=Strict; "
                           f"Path=/; Max-Age={REMEMBER_TTL_S}{flags}")]

def conv_cookie_headers(handler):
    """Set-Cookie for switching the active conversation, or clearing it."""
    value = getattr(handler, "_new_conv_cookie", None)
    clear = getattr(handler, "_clear_conv_cookie", False)
    if not value and not clear:
        return []
    flags = "; Secure" if handler._cookie_secure() else ""
    if clear:
        payload = f"{CONV_COOKIE}=; HttpOnly; SameSite=Strict; Path=/; Max-Age=0{flags}"
    else:
        payload = (f"{CONV_COOKIE}={value}; HttpOnly; SameSite=Strict; "
                   f"Path=/; Max-Age={REMEMBER_TTL_S}{flags}")
    return [("Set-Cookie", payload)]


def chat_conversations_post(handler, form):
    """POST /chat/conversations: start a new chat or open a saved one."""
    if not handler._web_chat_enabled():
        handler._chat_page()
        return
    handler._chat_view()
    choice = (form.get("conv") or [""])[0]
    if choice == "new":
        handler._new_conv_cookie = secrets.token_hex(4)
    elif choice == "main":
        handler._clear_conv_cookie = True
    elif _CONV_VALUE.fullmatch(choice or ""):
        handler._new_conv_cookie = choice
    else:
        handler._redirect("/chat", headers=handler._chat_cookie_headers())
        return
    handler._redirect("/chat", headers=handler._chat_cookie_headers() + conv_cookie_headers(handler))


def chat_clear_page(handler, error=None):
    """GET /chat/clear: say what would be deleted and ask. Deletes nothing."""
    if not handler._web_chat_enabled():
        handler._chat_page()
        return
    handler._chat_view(issue=False)
    handler._send(200, chat_module.render_clear_history_page(
        handler._chat_service().conversation_rows(handler._chat_browser_scope),
        form_token=handler._form_token(), error=error, theme=handler._theme(),
        nav=data_module.nav_for(handler.server.settings_data)),
        "text/html; charset=utf-8")


def chat_clear_post(handler, form):
    """POST /chat/clear: delete this browser's saved chats, once confirmed."""
    if not handler._web_chat_enabled():
        handler._chat_page()
        return
    if form.get("confirm") != ["yes"]:
        chat_clear_page(handler, error="Nothing was deleted. Confirm below to delete.")
        return
    handler._chat_view(issue=False)
    reason = handler._chat_service().clear_history(handler._chat_browser_scope)
    if reason:
        chat_clear_page(handler, error=reason)
        return
    handler._clear_conv_cookie = True
    handler._redirect("/chat?cleared=1", headers=conv_cookie_headers(handler))


def chat_attach_post(handler, form):
    """POST /chat/attach: an attached model starts a print intake in this chat.

    Editing a part stays on POST /chat/upload. This is the same submit
    a file dropped in chat uses, not a new print path.
    """
    del form
    if not handler._web_chat_enabled():
        handler._chat_page()
        return

    def handle(fields, files):
        del fields
        if not files:
            handler._chat_page(error="No file was attached.")
            return
        saved, reason = upload_module.save_upload(
            handler.server.settings_data, files[0][0], files[0][1])
        if saved is None:
            handler._chat_page(error=reason)
            return
        view = handler._chat_view()
        if not view.submit("", media_urls=[str(saved)]):
            handler._chat_page(error="Too many messages in the last minute; "
                                     "give the bot a moment to catch up.")
            return
        handler._redirect("/chat", headers=handler._chat_cookie_headers())

    refused = handler._receive_upload(handle)
    if refused:
        headers = [("Retry-After", "30")] if refused[0] == 503 else []
        handler._send(refused[0], shell.page(
            "error", f'<p class="error">{html.escape(refused[1])}</p>'
                     '<p><a href="/chat">Back</a></p>',
            path="/chat", theme=handler._theme()),
            "text/html; charset=utf-8", headers=headers)


def chat_post(handler, form):
    if not handler._web_chat_enabled():
        handler._chat_page()  # the disabled page, with the explanation
        return
    design_mode = (parse_qs(urlparse(handler.path).query).get("view") or [""])[0] == "design"
    if design_mode:
        handler._designs_post(form, route="/chat?view=design")
        return
    text = (form.get("text") or [""])[0].strip()
    if not text:
        handler._redirect("/chat")
        return
    # The configured chat AI lane is automatic. The bot still handles
    # deterministic commands and print confirmations through its normal pipeline.
    from ..bot.web import chat_llm_enabled
    ask_ai = chat_llm_enabled(handler.server.settings_data)
    if not handler._chat_view().submit(text, ask_ai=ask_ai):
        handler._chat_page(error="Too many messages in the last minute; "
                              "give the bot a moment to catch up.")
        return
    handler._redirect("/chat", headers=handler._chat_cookie_headers())

def chat_upload_post(handler, form):
    """POST /chat/upload: receive a part and start editing it in this chat (#1721).

    The Designs page upload's twin, in the browser's chat scope: the
    receive and the save are the upload machinery's own (save_upload
    into the inbox, .scad allowed as the design-source extra type),
    and the saved file is submitted as a /print-design edit through
    design_handlers.submit_uploaded_part, so the conversation, the
    Slice it / Change it / Cancel question and the intake hand-off all
    happen here in the chat, as they do for a file dropped on Discord.
    """
    if not handler._web_chat_enabled():
        handler._chat_page()  # the disabled page, with the explanation
        return
    data = handler.server.settings_data
    ready, reason = designs_module.design_availability(data)
    if not ready:
        handler._chat_page(error=reason)
        return
    data = handler.server.settings_data
    design_view = handler._design_view()
    model = designs_module.workshop_model(data, design_view)
    view = (design_view if model.get("session") is not None or design_view.busy()
            or design_view.entries() else handler._chat_view())

    def handle(fields, files):
        if not files:
            handler._html_refusal(400, "no file was attached", "/chat")
            return
        change = (fields.get("change") or [""])[0].strip()
        saved, reason = upload_module.save_upload(
            data, files[0][0], files[0][1],
            extra_exts=designs_module.EDIT_UPLOAD_EXTS)
        if saved is None:
            handler._html_refusal(507 if reason.startswith(upload_module.INBOX_FULL)
                                  else 400, reason, "/chat")
            return
        if not design_handlers_module.submit_uploaded_part(view, saved, change):
            handler._chat_page(error=f"{saved.name} is in the inbox, but the "
                                "edit could not be started (too many messages "
                                "in the last minute). Try again in a moment.")
            return
        handler._redirect("/chat", headers=handler._chat_cookie_headers())

    design_handlers_module.part_upload_refused(
        handler, handler._receive_upload(handle), "/chat")

def chat_choice_post(handler, form):
    if not handler._web_chat_enabled():
        handler._chat_page()  # the disabled page, with the explanation
        return
    clarify_id = (form.get("clarify_id") or [""])[0]
    try:
        index = int((form.get("index") or ["-1"])[0])
    except ValueError:
        index = -1
    if clarify_id and index >= 0:
        # A press can fail two ways, and neither may look like
        # success: the answer wait can time out (which used to
        # surface as a raw 500 from the outer POST guard), and the
        # press can resolve nothing — the question already closed,
        # or the press was refused — which used to redirect in
        # silence. Both come back as the page with an explanation.
        try:
            label = handler._chat_view().answer(clarify_id, index)
        except Exception:
            handler._chat_page(error="That answer didn't reach the bot "
                                  "in time. The question is still "
                                  "open — try again.")
            return
        if label is None:
            handler._chat_page(error="That answer wasn't accepted — "
                                  "the question may have closed, or "
                                  "the answer belongs to another step.")
            return
    handler._redirect("/chat")

def chat_state(handler):
    handler._json(200, chat_module.chat_state(
        handler._chat_view(issue=False) if handler._web_chat_enabled() else None))

def chat_live(handler):
    """GET /chat/live: the transcript fragment, not a full page.

    The chat poll replaces #live-region with this. The composer is not
    in the fragment, so typed text and focus stay put.
    """
    if not handler._web_chat_enabled():
        handler._send(200, '<div id="live-region"></div>', "text/html; charset=utf-8")
        return
    view = handler._chat_view(issue=False)
    handler._send(200, chat_module.render_live_region(view, form_token=handler._form_token()),
                  "text/html; charset=utf-8", headers=handler._chat_cookie_headers())

def chat_inbox_post(handler, form):
    """POST /chat/inbox: start a print intake from one inbox file, in chat.

    The same submit POST /workflow/start uses. The file stays in the
    inbox. The browser lands on /chat, not /workflow.
    """
    if not handler._web_chat_enabled():
        handler._chat_page()
        return
    name = (form.get("name") or [""])[0]
    data = handler.server.settings_data
    if name not in {row[0] for row in upload_module.list_inbox(data)}:
        handler._redirect("/upload")
        return
    view = handler._chat_view()
    if view.busy() or view.open_prompt():
        handler._chat_page(error="A conversation is already running. "
                                 "Finish it before starting another file.")
        return
    path = upload_module.inbox_dir(data) / name
    if not view.submit("", media_urls=[str(path)]):
        handler._chat_page(error="Too many messages in the last minute; "
                                 "give the bot a moment to catch up.")
        return
    handler._redirect("/chat", headers=handler._chat_cookie_headers())

def workflow_page(handler, notice=None, error=None):
    if not handler._web_chat_enabled():
        # The workflow runs on the web chat service, which is never
        # built while the switch is off: a page that says so, like
        # the chat page's disabled state.
        handler._send(200, workflow_module.render_workflow_disabled_page(
            theme=handler._theme(),
            nav=data_module.nav_for(handler.server.settings_data)),
            "text/html; charset=utf-8")
        return
    view = handler._chat_view()
    receipt = workflow_module.latest_receipt(handler.server.settings_data,
                                             view.scope)
    handler._send(200, workflow_module.render_workflow_page(
        view, receipt, form_token=handler._form_token(),
        notice=notice, error=error, theme=handler._theme(),
        nav=data_module.nav_for(handler.server.settings_data)),
        "text/html; charset=utf-8", headers=handler._chat_cookie_headers())

def workflow_state(handler):
    handler._json(200, chat_module.chat_state(
        handler._chat_view(issue=False) if handler._web_chat_enabled() else None))

def workflow_busy(handler, view):
    """True while this session's workflow is mid-flight: a turn
    running or a question open. A second start would queue a second
    intake behind it in the same conversation, so the start routes
    refuse and point at the running one."""
    return bool(view.busy() or view.open_prompt())

def workflow_link_post(handler, form):
    if not handler._web_chat_enabled():
        handler._workflow_page()
        return
    url = (form.get("url") or [""])[0].strip()
    if not url:
        handler._redirect("/workflow")
        return
    view = handler._chat_view()
    if handler._workflow_busy(view):
        handler._workflow_page(error="A workflow is already running. "
                                  "Finish it, or wait for it to end, "
                                  "before starting another.")
        return
    if not view.submit(url):
        handler._workflow_page(error="Too many messages in the last "
                                  "minute; give the bot a moment to "
                                  "catch up.")
        return
    handler._redirect("/workflow", headers=handler._chat_cookie_headers())

def workflow_choice_post(handler, form):
    if not handler._web_chat_enabled():
        handler._workflow_page()
        return
    clarify_id = (form.get("clarify_id") or [""])[0]
    try:
        index = int((form.get("index") or ["-1"])[0])
    except ValueError:
        index = -1
    if clarify_id and index >= 0:
        # The chat page's press rules, verbatim: a timed-out or
        # refused press comes back as the page with an explanation,
        # never a silent redirect that looks like success.
        try:
            label = handler._chat_view().answer(clarify_id, index)
        except Exception:
            log.warning("workflow page answer for %s did not reach the bot",
                        clarify_id, exc_info=True)
            handler._workflow_page(error="That answer didn't reach the "
                                      "bot in time. The question is "
                                      "still open, try again.")
            return
        if label is None:
            handler._workflow_page(error="That answer wasn't accepted, "
                                      "the question may have closed, "
                                      "or the answer belongs to "
                                      "another step.")
            return
    handler._redirect("/workflow")

def workflow_start_post(handler, form):
    """POST /workflow/start: begin the workflow for one inbox file.

    The name is checked against the inbox listing the Upload page
    shows (upload.list_inbox), so only a file that is really in the
    inbox can be named; the file stays in the inbox and is submitted
    to the intake as the upload it is."""
    if not handler._web_chat_enabled():
        handler._workflow_page()
        return
    name = (form.get("name") or [""])[0]
    data = handler.server.settings_data
    if name not in {row[0] for row in upload_module.list_inbox(data)}:
        handler._workflow_page(error="That file is no longer in the "
                                  "inbox, so no workflow was started.")
        return
    view = handler._chat_view()
    if handler._workflow_busy(view):
        handler._workflow_page(error="A workflow is already running. "
                                  "Finish it, or wait for it to end, "
                                  "before starting another.")
        return
    path = upload_module.inbox_dir(data) / name
    if not view.submit("", media_urls=[str(path)]):
        handler._workflow_page(error="Too many messages in the last "
                                  "minute; give the bot a moment to "
                                  "catch up.")
        return
    handler._redirect("/workflow", headers=handler._chat_cookie_headers())

def workflow_upload_post(handler, form):
    """POST /workflow/upload: receive a file and start its workflow.

    The receive is the Upload page's own (_receive_upload: streamed
    to a spool file, size and quota checked before a byte lands);
    the save is save_upload into the inbox; then the saved file is
    submitted to the intake at once, which is the difference from
    the Upload page: there the file waits for a chat pickup."""
    if not handler._web_chat_enabled():
        handler._workflow_page()
        return
    view = handler._chat_view()
    if handler._workflow_busy(view):
        handler._workflow_page(error="A workflow is already running. "
                                  "Finish it, or wait for it to end, "
                                  "before starting another.")
        return

    def handle(fields, files):
        if not files:
            handler._html_refusal(400, "no file was attached", "/workflow")
            return
        saved, reason = upload_module.save_upload(
            handler.server.settings_data, files[0][0], files[0][1])
        if saved is None:
            handler._html_refusal(507 if reason.startswith(upload_module.INBOX_FULL)
                               else 400, reason, "/workflow")
            return
        if not view.submit("", media_urls=[str(saved)]):
            handler._workflow_page(
                notice=f"{saved.name} is in the inbox, but the "
                       "workflow could not be started (too many "
                       "messages in the last minute). Start it from "
                       "the Upload page in a moment.")
            return
        handler._redirect("/workflow",
                       headers=handler._chat_cookie_headers())

    refused = handler._receive_upload(handle)
    if refused:
        headers = [("Retry-After", "30")] if refused[0] == 503 else []
        handler._send(refused[0], shell.page(
            "error", f'<p class="error">{html.escape(refused[1])}</p>'
                     '<p><a href="/workflow">Back</a></p>',
            path="/workflow", theme=handler._theme()),
            "text/html; charset=utf-8", headers=headers)

def workflow_download_route(handler, rest):
    """GET /workflow/download/<intake id>/<n>: one sliced file.

    ``rest`` is exactly an intake id and a plate position. The file
    is resolved by print_handy.webui.workflow from this session's
    own receipt: only a file that receipt names can be served, and
    an intake id from another session resolves nothing here."""
    segments = [segment for segment in rest.split("/") if segment != ""]
    path = None
    if len(segments) == 2 and handler._web_chat_enabled():
        view = handler._chat_view(issue=False)
        path = workflow_module.download_target(
            handler.server.settings_data, view.scope, segments[0], segments[1])
    if path is None:
        handler._json(404, {"ok": False, "reason": "no such sliced file"})
        return
    handler._send_file(path, workflow_module.content_type(path),
                    headers=[("Content-Disposition",
                              f'attachment; filename="{path.name}"'),
                             ("Cache-Control", "no-store")])

