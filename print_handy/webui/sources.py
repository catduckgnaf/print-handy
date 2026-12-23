"""The Web UI Sources page: where model links can be dropped.

One row per entry in the one registry
(:mod:`print_handy.core.model_sources`) — the same list link intake,
the per-site dispatch and the chat ``/print-source`` report read, so
this page cannot drift from what the bot actually accepts. Login sites
show their saved-credential state through
:func:`print_handy.core.site_accounts.credential_state`, which reports
a state word only; a credential itself is never rendered.

The registry table is read-only. The page offers two actions: the
Start with a link form (#1450), which hands a pasted link to the
workflow page, where the intake runs with its questions as on-page
buttons, ending in a download or a print start; and Connect a site,
one form per login site with the same walkthrough chat shows
(site_accounts.walkthrough) and a masked box whose value is checked
(accept_pasted) and written to the site's token file (save_token). The
value never enters a chat transcript, and the page never renders it.
"""
from __future__ import annotations

import re

from ..core import model_sources, site_accounts
from . import shell

_esc = shell._esc

_KIND_TEXT = {
    "login": "Full support — a saved login is needed to download",
    "open": "Full support — no login needed",
    "listing": "Listing only — the site's files cannot be downloaded",
    "none": "Not supported",
    "direct": "Full support — the file itself, from any host",
}


def _status(source):
    """The status cell for one registry entry; never a credential."""
    if source.kind == "open" or source.kind == "direct":
        return "Ready"
    if source.kind == "none":
        return "—"
    if source.site not in site_accounts.LOGIN_SITES:
        # A listing site with no saved credential to check (MakerOnline):
        # credential_state only knows the login sites and raises for others.
        return "No key needed"
    state = site_accounts.credential_state(source.site)
    if state == "ready":
        return "Connected" if source.kind == "login" else "Key saved"
    if state == "expired":
        return "Login expired"
    return "Not connected" if source.kind == "login" else "Needs your API key"


def sources_rows():
    """(label, hosts, kind text, status, note) per registry entry."""
    rows = []
    for source in model_sources.SOURCES:
        hosts = ", ".join(source.hosts[::2]) if source.hosts else ""
        rows.append((source.label, hosts, _KIND_TEXT[source.kind],
                     _status(source), source.note))
    direct = model_sources.DIRECT
    rows.append((direct.label, "any host, Dropbox included",
                 _KIND_TEXT[direct.kind], _status(direct), direct.note))
    return rows


_CODE = re.compile(r"`([^`]+)`")
_BOLD = re.compile(r"\*\*([^*]+)\*\*")
_URL = re.compile(r"(?<![\w\"'=>])(https?://[^\s<]+?)(?=[.,)]?(?:\s|$|<))")
_STATE_TEXT = {"ready": "Connected", "expired": "Login expired",
               "empty": "Saved login is empty", "missing": "Not connected"}


def _link(match):
    """A bare link that wraps between its parts instead of inside a word."""
    url = match.group(1)
    shown = re.sub(r"(/+)(?=[^/])", r"\1<wbr>", url)
    return f'<a href="{url}" target="_blank" rel="noopener noreferrer">{shown}</a>'


def _inline(text):
    """The walkthrough's chat markup as HTML: `code`, **bold**, bare links."""
    out = []
    for n, piece in enumerate(_CODE.split(str(text))):
        if n % 2:
            out.append(f"<code>{_esc(piece)}</code>")
            continue
        piece = _BOLD.sub(r"<strong>\1</strong>", _esc(piece))
        out.append(_URL.sub(_link, piece))
    return "".join(out).replace("\n", "<br>")


def _connect_section(form_token, open_site=None):
    """Connect a site: per login site, the walkthrough and a masked paste box."""
    parts = [
        "<h2 id=\"connect\">Connect a site</h2>",
        "<p>Sites that download only for a signed-in account need your login token. "
        "Paste it here and Print Handy saves it on this machine, readable only by the "
        "account Print Handy runs as. It is never shown again, never logged and never "
        "posted in chat. Chat asks for it too when a download first needs it.</p>"]
    for acc in site_accounts.LOGIN_SITES.values():
        state = site_accounts.credential_state(acc.site)
        intro, steps = site_accounts.walkthrough(acc.site)
        opened = " open" if acc.site == open_site else ""
        parts.append(
            f'<details class="disclosure wrap-anywhere" id="connect-{_esc(acc.site)}"{opened}><summary><strong>{_esc(acc.label)}</strong>'
            f": {_esc(_STATE_TEXT.get(state, state))}</summary>"
            f"<p>{_inline(intro)}</p><ol>"
            + "".join(f"<li>{_inline(step)}</li>" for step in steps)
            + "</ol>"
            f'<form method="post" action="/sources/connect" autocomplete="off">'
            f'<input type="hidden" name="_csrf" value="{_esc(form_token)}">'
            f'<input type="hidden" name="site" value="{_esc(acc.site)}">'
            f"<p><label>{_esc(acc.label)} token "
            f'<input name="token" type="password" required autocomplete="off" '
            f'spellcheck="false" placeholder="{_esc(_plain(acc.shape))}"></label> '
            f'<button type="submit">{"Replace" if state == "ready" else "Save"}</button></p></form>'
            f"<p class=\"help\">Saved as <code>{_esc(site_accounts.display_path(acc.site))}</code>. "
            f'Details: <a href="{_esc(acc.docs_url)}" target="_blank" rel="noopener noreferrer">'
            f"{_esc(acc.doc_section)}</a>.</p></details>")
    return "".join(parts)


def _plain(text):
    return _CODE.sub(r"\1", str(text))


def connect(site, raw):
    """``(notice, error)`` for a pasted token: saved, or the reason it was not.

    Neither text ever contains the pasted value.
    """
    if site not in site_accounts.LOGIN_SITES:
        return None, "That is not a site Print Handy connects to."
    acc = site_accounts.LOGIN_SITES[site]
    token, problem = site_accounts.accept_pasted(site, raw)
    if problem:
        # Chat's wording offers `cancel`; a form needs no way out.
        return None, re.sub(r",? or reply `cancel`", "", problem)
    try:
        site_accounts.save_token(site, token)
    except OSError as exc:
        return None, (f"Couldn't save the {acc.label} token to {site_accounts.display_path(site)} "
                      f"({exc.strerror or type(exc).__name__}).")
    return (f"{acc.label} connected. If chat is waiting on this login, press Saved, try again "
            f"there; otherwise just post the {acc.label} link."), None


def render_sources_page(*, theme=shell.DEFAULT_THEME, nav=None, form_token: str = "",
                        chat_enabled: bool = True, notice=None, error=None, open_site=None):
    """The GET /sources page: every place a model link can come from."""
    parts = []
    if notice:
        parts.append(f'<p class="notice">{_esc(notice)}</p>')
    if error:
        parts.append(f'<p class="error">{_esc(error)}</p>')
    parts += [
        "<p>Drop a link to a model on any of these sites in chat and "
        "Print Handy fetches it, slices it and asks before printing. "
        "This list is the same registry the bot's link intake reads, "
        "so what is listed here is what works.</p>",
    ]
    # Start with a link (#1450): the form hands the link to the workflow
    # page, which runs the same intake with its questions as on-page
    # buttons and ends in a download or a print start. Offered only
    # while web chat can run the workflow. (This supersedes the #1443
    # stopgap form that handed the link to web chat; the Sliced files
    # page from #1443 remains the archive-wide download surface.)
    if chat_enabled:
        parts.append(
            "<h2>Start with a link</h2>"
            "<p>Paste a link to a model below and the "
            "<a href=\"/workflow\">workflow</a> runs here in the "
            "browser: the same questions chat asks, as buttons on the "
            "page, ending in a file to download or a print start.</p>"
            "<form method=\"post\" action=\"/workflow/link\">"
            f"<input type=\"hidden\" name=\"_csrf\" value=\"{_esc(form_token)}\">"
            "<p><label>Model link "
            "<input name=\"url\" type=\"url\" required "
            "placeholder=\"https://…\"></label> "
            "<button type=\"submit\">Start the workflow</button></p></form>")
    else:
        parts.append(
            "<h2>Start with a link</h2>"
            "<p>Web chat is not enabled on this install, so a link "
            "cannot be started from this page. Paste the link in "
            "Discord, Telegram or Matrix instead.</p>")
    body = [
        (_esc(label), _esc(kind), _esc(status),
         _esc(hosts), _esc(note))
        for label, hosts, kind, status, note in sources_rows()
    ]
    parts.append(shell.render_table(
        ("Source", "Support", "Status", "Site", "Notes"), body))
    parts.append(_connect_section(form_token, open_site))
    parts.append(
        "<p>Uploading a file instead? Use the <a href=\"/upload\">upload "
        "page</a>, or drop the .stl/.3mf file in chat directly.</p>")
    return shell.page("sources", "".join(parts), path="/sources",
                      theme=theme, heading="Model sources", nav=nav)


__all__ = ["connect", "render_sources_page", "sources_rows"]
