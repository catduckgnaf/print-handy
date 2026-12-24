"""The Web UI route table: every route and its one declared policy (#1319).

The server (``server._Handler``) answers a request only through
:func:`resolve` and the policy middleware (``_Handler._policy``); a
route handler never checks a credential itself. Each route declares
exactly one policy:

``public``
    No credential. The health probe, the login form and its POST,
    logout (it ends only the caller's own session), the ``/setup``
    redirect, the favicon and branding icons (a browser asks for them
    before or without a login), the PWA install plumbing (manifest,
    service worker, offline page and the fixed install icons, #450),
    and the read-only refusal for unsupported methods.
``session``
    The read rule: access is open, or the ``X-WebUI-Token`` header
    matches, or a live login session. A browser navigation without it
    goes to ``/login``; anything else gets the JSON 401 (429 while the
    address is locked out).
``session+csrf``
    The form-write rule. While access is open, the per-process form
    token from the page. On a claimed install, the header, or a live
    session AND the form token bound to that session. Every page embeds
    the token for its own posture (``_Handler._form_token``), so there
    is one token kind per posture and no route accepts the other kind
    (#1588). The form is read before the check, so a malformed body
    keeps its 413/415/400 answer; a refusal is the themed 403 page with
    a Back link to ``back``. A multipart upload is gated on the read
    rule before its body is read and checked again once its fields are
    parsed.
``header``
    The JSON API write rule: access is open, or the header matches. A
    login session never authorizes these, and they take JSON bodies
    only, so a cross-site HTML form cannot reach them.
``link-token``
    A no-login upload link: the token in the address is the whole
    credential and opens that form only. Checked before the body is
    read and again after it is received.

Routes are tried in table order and the first match wins. A pattern is
an exact path, or a path with one ``*`` that matches any text (slashes
included) between its prefix and suffix; the ``*`` text, URL-decoded
when ``decode``, is the handler's argument. Every method ends with a
catch-all row, so no request reaches a handler undeclared.
"""

from dataclasses import dataclass
from typing import Optional, Tuple

PUBLIC = "public"
SESSION = "session"
SESSION_CSRF = "session+csrf"
HEADER = "header"
LINK_TOKEN = "link-token"
POLICIES = (PUBLIC, SESSION, SESSION_CSRF, HEADER, LINK_TOKEN)

METHODS = ("GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS")


@dataclass(frozen=True)
class Route:
    """One declared route.

    ``handler`` names the ``_Handler`` method that answers it. It is
    called with the ``*`` capture when the pattern has one, then the
    request path when ``pass_path``, then the parsed form for a
    ``session+csrf`` route (None for a multipart upload).

    ``back``: the Back link of a refused ``session+csrf`` form;
    ``{arg}`` is the URL-quoted capture.
    ``prechecks``: run the access re-sync, the broken-login-file 503
    and the host (DNS-rebinding) check first. Only the read-only
    refusal for the other methods skips them, as it always has.
    ``host_check``: the host check; off only for the liveness probe.
    ``claim_lock``: authorize and answer inside the claim lock with the
    access re-read, so two racing first claims cannot both win.
    ``multipart``: a multipart body is gated before it is read.
    """

    method: str
    pattern: str
    policy: str
    handler: str
    back: str = "/"
    pass_path: bool = False
    decode: bool = True
    prechecks: bool = True
    host_check: bool = True
    claim_lock: bool = False
    multipart: bool = False

    def match(self, path) -> Tuple[bool, Optional[str]]:
        """(matched, capture): capture is None for an exact pattern."""
        if "*" not in self.pattern:
            return path == self.pattern, None
        prefix, suffix = self.pattern.split("*", 1)
        if not (path.startswith(prefix) and path.endswith(suffix)):
            return False, None
        return True, path[len(prefix):len(path) - len(suffix)]


def _get(pattern, policy, handler, **kw):
    return Route("GET", pattern, policy, handler, **kw)


def _post(pattern, policy, handler, **kw):
    return Route("POST", pattern, policy, handler, **kw)


ROUTES = (
    # -- GET ---------------------------------------------------------------
    # Unauthenticated by design: the container healthcheck probes it, and
    # liveness must not depend on the token or the Host header.
    _get("/healthz", PUBLIC, "_healthz", host_check=False),
    _get("/setup", PUBLIC, "_setup_redirect"),
    _get("/login", PUBLIC, "_login_page"),
    # The favicon and the branding icons (#1456): a browser asks for
    # these on every page, the login page included, before it holds any
    # session, so they answer without one. Only the fixed icon names in
    # the server's allowlist are served; anything else under /static/
    # gets the handler's 404.
    _get("/favicon.ico", PUBLIC, "_favicon_route"),
    _get("/static/*", PUBLIC, "_static_route", decode=False),
    # PWA install plumbing (#450 Phase 1): public by design, like the
    # login form — a browser fetches the manifest, the service worker
    # and the offline page before any sign-in, and none of them carries
    # state, a credential, or printer data. The install icons ride the
    # /static/* row above (the maskable icon is in the same allowlist).
    _get("/manifest.webmanifest", PUBLIC, "_pwa_manifest"),
    _get("/manifest.json", PUBLIC, "_pwa_manifest"),
    _get("/sw.js", PUBLIC, "_pwa_service_worker"),
    _get("/offline", PUBLIC, "_pwa_offline"),
    _get("/u/*", LINK_TOKEN, "_token_upload_page"),
    _get("/walkthrough", SESSION, "_walkthrough_page"),
    _get("/", SESSION, "_status_page"),
    _get("/api/status", SESSION, "_api_status"),
    # The cheap printer roster (#1400): configuration only, no doctor run.
    _get("/api/printers", SESSION, "_api_printers"),
    _get("/data", SESSION, "_data_route", pass_path=True),
    # The sanitized diagnostics bundle as a download (#1719), linked
    # from the Settings page's Logging section. Read-only and behind
    # the same session rule as every page: the bundle is sanitized,
    # but it still describes this install.
    _get("/diagnostics/download", SESSION, "_diagnostics_download_route"),
    _get("/wrapped", SESSION, "_data_route", pass_path=True),
    _get("/api/data", SESSION, "_data_route", pass_path=True),
    _get("/api/wrapped", SESSION, "_data_route", pass_path=True),
    _get("/wrapped/video-file", SESSION, "_wrapped_video_file_route"),
    _get("/api/wrapped/video-status", SESSION, "_wrapped_video_status_route"),
    _get("/wrapped/reel-file", SESSION, "_wrapped_reel_file_route"),
    _get("/api/wrapped/reel-status", SESSION, "_wrapped_reel_status_route"),
    # Firmware and updates per printer, from the firmware feed (#1280 I).
    _get("/firmware", SESSION, "_firmware_route"),
    _get("/cost", SESSION, "_cost_page"),
    _get("/api/cost", SESSION, "_cost_page"),
    # Click-to-update (#1610): the confirmation page, the running job's
    # status page, and toast dismissal.
    _get("/firmware/update", SESSION, "_firmware_update_route"),
    _get("/firmware/update/status", SESSION, "_firmware_update_status_route"),
    # Channel switch (#1634): the picker/confirmation page and the
    # running job's status page.
    _get("/firmware/channel", SESSION, "_firmware_channel_route"),
    _get("/firmware/channel/status", SESSION, "_firmware_channel_status_route"),
    _get("/readyz", SESSION, "_readyz"),
    # /status, /spools, /camera/snapshot and /screen/snapshot per printer.
    _get("/api/printers/*", SESSION, "_printer_status_route", decode=False),
    _get("/spools", SESSION, "_spools_index"),
    _get("/printers", SESSION, "_printers_page"),
    _get("/printers/*/screen", SESSION, "_screen_page"),
    _get("/spools/*", SESSION, "_spools_page"),
    _get("/config", SESSION, "_config_page"),
    _get("/notifications", SESSION, "_notifications_page"),
    _get("/printer-settings", SESSION, "_printer_settings_page"),
    _get("/chat", SESSION, "_chat_page"),
    _get("/chat/state", SESSION, "_chat_state"),
    # The retired Workflow page (#2331): both reads redirect to chat, which
    # still serves its plates through the download row.
    _get("/workflow", SESSION, "_workflow_page"),
    _get("/workflow/state", SESSION, "_workflow_state"),
    _get("/workflow/download/*", SESSION, "_workflow_download_route", decode=False),
    _get("/upload", SESSION, "_upload_page"),
    _get("/convert", SESSION, "_convert_page"),
    _get("/convert/file/*", SESSION, "_convert_file_route", decode=False),
    _get("/sources", SESSION, "_sources_page"),
    _get("/designs", SESSION, "_designs_page"),
    _get("/designs/*", SESSION, "_design_route", decode=False),
    _get("/sliced", SESSION, "_sliced_route"),
    _get("/sliced/*", SESSION, "_sliced_route", decode=False),
    _get("/settings-report/*", SESSION, "_settings_report_route", decode=False),
    _get("/editable-export/*", SESSION, "_editable_export_route", decode=False),
    _get("/conversion-report/*", SESSION, "_conversion_report_route", decode=False),
    _get("/slice-result/*", SESSION, "_slice_result_route", decode=False),
    _get("/u1-feasibility/*", SESSION, "_u1_feasibility_route", decode=False),
    _get("/external-intake", SESSION, "_external_intake_route"),
    # Running-low restock export (#1757). Exact path, above the catch-all.
    _get("/data/restock.csv", SESSION, "_restock_csv_route"),
    # Chat transcript fragment (#1763): the poll patches this, it does not reload.
    _get("/chat/live", SESSION, "_chat_live"),
    # Clear chat history (#1763): the page that asks first.
    _get("/chat/clear", SESSION, "_chat_clear_page"),
    # Versioned reads and the event stream (#1755). The events row is
    # exact so it wins over /api/v1/*.
    _get("/api/v1/events", SESSION, "_api_v1_events"),
    _get("/api/v1/*", SESSION, "_api_v1_get", decode=False),
    # Anything else: the themed 404 for a browser, JSON otherwise, behind
    # the read rule like every page.
    _get("*", SESSION, "_not_found", decode=False),
    # -- POST --------------------------------------------------------------
    _post("/u/*", LINK_TOKEN, "_token_upload_submit"),
    _post("/login", PUBLIC, "_login_submit"),
    _post("/chat", SESSION_CSRF, "_chat_post", back="/chat"),
    _post("/chat/upload", SESSION_CSRF, "_chat_upload_post", back="/chat", multipart=True),
    _post("/chat/attach", SESSION_CSRF, "_chat_attach_post", back="/chat", multipart=True),
    _post("/chat/choice", SESSION_CSRF, "_chat_choice_post", back="/chat"),
    _post("/chat/new", SESSION_CSRF, "_chat_design_new_post", back="/chat"),
    _post("/chat/inbox", SESSION_CSRF, "_chat_inbox_post", back="/upload"),
    _post("/chat/conversations", SESSION_CSRF, "_chat_conversations_post", back="/chat"),
    _post("/chat/clear", SESSION_CSRF, "_chat_clear_post", back="/chat/clear"),
    _post("/designs", SESSION_CSRF, "_designs_post", back="/designs"),
    _post("/designs/upload", SESSION_CSRF, "_designs_upload_post", back="/designs", multipart=True),
    _post("/designs/choice", SESSION_CSRF, "_designs_choice_post", back="/designs"),
    _post("/designs/new", SESSION_CSRF, "_designs_new_post", back="/designs"),
    _post("/designs/*/continue", SESSION_CSRF, "_designs_continue_post", back="/designs",
          decode=False),
    _post("/external-intake/confirm", SESSION_CSRF, "_external_intake_confirm_post", back="/external-intake"),
    _post("/workflow/link", SESSION_CSRF, "_workflow_link_post", back="/chat"),
    # Connect a model site (Sources page): a pasted login token saved to its token file.
    _post("/sources/connect", SESSION_CSRF, "_sources_connect_post", back="/sources"),
    _post("/workflow/choice", SESSION_CSRF, "_workflow_choice_post", back="/chat"),
    _post("/workflow/start", SESSION_CSRF, "_workflow_start_post", back="/chat"),
    _post("/workflow/upload", SESSION_CSRF, "_workflow_upload_post", back="/chat", multipart=True),
    _post("/upload", SESSION_CSRF, "_upload_post", back="/upload", multipart=True),
    _post("/convert", SESSION_CSRF, "_convert_post", back="/convert", multipart=True),
    _post("/convert/send", SESSION_CSRF, "_convert_send_post", back="/convert"),
    # Ends only the caller's own session: the worst a cross-origin post
    # can do is sign the operator out.
    _post("/logout", PUBLIC, "_logout"),
    _post("/walkthrough", SESSION_CSRF, "_walkthrough_post", back="/walkthrough",
          claim_lock=True),
    # The Wrapped page embeds the session-bound form token like every
    # other page (#1588), so these take the plain session+csrf rule.
    _post("/cost", SESSION_CSRF, "_cost_post", back="/cost", multipart=True),
    _post("/wrapped/video", SESSION_CSRF, "_wrapped_video_post", back="/wrapped"),
    _post("/wrapped/reel", SESSION_CSRF, "_wrapped_reel_post", back="/wrapped"),
    _post("/wrapped/share", SESSION_CSRF, "_wrapped_share_post", back="/wrapped"),
    _post("/data/restock", SESSION_CSRF, "_restock_post", back="/data"),
    # The Firmware page's update confirmation form (#1610): a browser
    # form POST, so session+csrf like the other browser writes; the
    # handler additionally requires [webui] controls_enabled.
    _post("/firmware/update", SESSION_CSRF, "_firmware_update_post", back="/firmware"),
    # The channel switch's confirmation form (#1634): session+csrf like
    # the update form; the handler additionally requires controls on.
    _post("/firmware/channel", SESSION_CSRF, "_firmware_channel_post", back="/firmware"),
    # Toast dismissal changes stored state, so it is a session+CSRF POST
    # like every other state change (#1614 review), never a GET link.
    _post("/notifications/dismiss", SESSION_CSRF, "_notifications_dismiss_post", back="/"),
    _post("/config/preview", SESSION_CSRF, "_config_preview", back="/config"),
    _post("/config", SESSION_CSRF, "_config_save", back="/config"),
    # The one save of the Settings page, the printer editor and the setup
    # walkthrough's settings steps; ``_surface`` names the page. The claim
    # lock is the walkthrough's own rule, which it carries here too.
    _post("/config/save", SESSION_CSRF, "_settings_save", back="/config",
          claim_lock=True),
    # Kept for older clients: the one-field save and the printer form.
    _post("/config/field", SESSION_CSRF, "_config_field_save", back="/config"),
    _post("/printer-settings", SESSION_CSRF, "_printer_settings_save",
          back="/printer-settings"),
    _post("/debug", SESSION_CSRF, "_debug_post", back="/"),
    _post("/printers", SESSION_CSRF, "_printers_post", back="/printers"),
    _post("/spools/*", SESSION_CSRF, "_spools_page_post", back="/spools/{arg}"),
    # The Status page E-stop button (a browser cannot send the header).
    _post("/dashboard/estop/*", SESSION_CSRF, "_dashboard_estop_post", back="/"),
    # The printer screen page's tap (#1626; same browser constraint).
    _post("/printers/*/screen/touch", SESSION_CSRF, "_screen_touch_post",
          back="/printers/{arg}/screen"),
    # The printer screen page's HelixScreen pairing (#1720; same
    # browser constraint, same controls gate inside screen.pair).
    _post("/printers/*/screen/pair", SESSION_CSRF, "_screen_pair_post",
          back="/printers/{arg}/screen"),
    # Header-token upload (#1548): multipart, the header only, like the
    # other API writes — a header client cannot use the session+CSRF
    # upload page or a minted link. Exact row, so it wins over the
    # catch-all and never reaches the printer POST route.
    _post("/api/upload", HEADER, "_api_upload_post"),
    # Printer controls and spool actions: JSON, the header only.
    _post("/api/printers/*", HEADER, "_printer_post_route", decode=False),
    _post("*", PUBLIC, "_read_only", decode=False),
    # -- every other method: the read-only refusal, as before ---------------
    *(Route(method, "*", PUBLIC, "_read_only", decode=False, prechecks=False)
      for method in ("PUT", "DELETE", "PATCH", "HEAD", "OPTIONS")),
)


def resolve(method, path):
    """(route, capture) for a request: the first row that matches.

    Every method in METHODS ends with a catch-all row, so this never
    returns None for them."""
    for route in ROUTES:
        if route.method != method:
            continue
        matched, capture = route.match(path)
        if matched:
            return route, capture
    return None, None
