"""The Web UI Printers page (#875): the roster with per-printer actions,
and Add a printer.

Adding goes through :func:`print_handy.roster_write.add_printer`, the same
writer guided onboarding uses: the candidate file is validated by the real
settings loader, the previous file is backed up, the write is atomic, and
an existing printer is never dropped. Secrets (a Bambu access code, a
PrusaLink API key) are never typed here; the entry names the environment
variable that carries them, as onboarding does.
"""

from __future__ import annotations

from urllib.parse import quote

from .. import printers
from ..bot.guided import _bambu_env_name, _prusa_env_name
from . import shell
from .pages import CSRF_FIELD

_ADDRESS = {
    # connection kind -> (entry key, label, placeholder)
    "moonraker": ("moonraker_url", "Moonraker URL", "http://192.168.1.50:7125"),
    "octoprint": ("octoprint_url", "OctoPrint URL", "http://192.168.1.50"),
    "bambulab_lan": ("lan_host", "Printer IP address", "192.168.1.50"),
    "prusalink": ("link_host", "Printer IP address", "192.168.1.50"),
    "elegoo_sdcp": ("host", "Printer IP address", "192.168.1.50"),
    "flashforge_stock": ("host", "Printer IP address", "192.168.1.50"),
}


_esc = shell._esc


def build_entry(form, roster):
    """The roster entry a submitted Add form describes, or ``(None, error)``."""
    def one(name):
        return ((form.get(name) or [""])[0]).strip()

    name, model_key, address = one("name"), one("model"), one("address")
    if not name:
        return None, "Give the printer a name."
    if model_key not in printers.MODELS:
        return None, "Pick the printer model from the list."
    from ..bot.guided import _derive_printer_id
    pid = _derive_printer_id(name, {entry["id"] for entry in roster})
    entry = {"id": pid, "model": model_key, "name": name}
    conn = printers.MODELS[model_key].vendor.connection
    if address and conn in _ADDRESS:
        entry[_ADDRESS[conn][0]] = address
        if conn == "bambulab_lan":
            serial = one("serial")
            if not serial:
                return None, "A Bambu printer on the LAN needs its serial number too."
            entry["lan_serial"] = serial
            entry["lan_access_code_env"] = _bambu_env_name(pid)
        elif conn == "prusalink":
            entry["api_key_env"] = _prusa_env_name(pid)
    return entry, None


def _choice(form, name):
    return ((form.get(name) or [""])[0]).strip()


def _routed_entry(form, roster, environ):
    """The entry plus the channel choice, or ``(None, error)``."""
    from .. import second_printer
    from .. import settings

    entry, error = build_entry(form, roster)
    if entry is None:
        return None, error or "Nothing to add."
    choice = _choice(form, "routing")
    channel = _choice(form, "channel")
    home = ""
    claimed = []
    if environ is not None:
        try:
            current = settings.load(environ=environ)
            for section, key in (("discord", "chat_id"), ("telegram", "chat_id"), ("matrix", "room_id")):
                value = str((current.get(section) or {}).get(key) or "")
                if value and not home:
                    home = value
            for item in current.get("printers") or []:
                if item.get("chat_id"):
                    claimed.append(str(item["chat_id"]))
        except settings.SettingsError:
            return None, "Could not load the current printer settings. Nothing was changed."
    routed, refusal = second_printer.route_entry(
        entry, choice, channel, home_channel=home, claimed=claimed)
    if refusal:
        return None, refusal
    return routed, None


def preview(form, roster, *, environ=None):
    """The migration preview. Writes nothing. Returns ``(ok, text)``."""
    from .. import roster_write
    from .. import second_printer

    entry, error = _routed_entry(form, roster, environ)
    if entry is None:
        return False, error
    choice = _choice(form, "routing") or "shared"
    try:
        planned = roster_write.add_printer(entry, environ=environ, apply=False)
    except roster_write.RosterWriteError as exc:
        return False, str(exc)
    return True, second_printer.preview_text(planned, choice=choice)


def add(form, roster, *, environ=None):
    """Append the submitted printer. Returns ``(ok, message)``."""
    from .. import roster_write
    from .. import second_printer

    entry, error = _routed_entry(form, roster, environ)
    if entry is None:
        return False, error or "Nothing to add."
    choice = _choice(form, "routing") or "shared"
    try:
        result = roster_write.add_printer(entry, environ=environ)
    except roster_write.RosterWriteError as exc:
        return False, str(exc)
    if result.get("backup"):
        try:
            second_printer.record_activation(
                result, before_ids=[item["id"] for item in roster], choice=choice)
        except OSError:
            failures = second_printer.rollback_save(result)
            if failures:
                instructions = "; ".join(
                    f"restore {path} from {backup}" for path, backup in failures)
                return False, ("Activation recording failed and rollback could not restore "
                               f"all settings; {instructions} before restarting.")
            return False, "Activation recording failed; the previous settings were restored. Nothing was restarted."
    secret = ""
    for key in ("lan_access_code_env", "api_key_env"):
        if entry.get(key):
            secret = (f" Put its secret in the environment variable {entry[key]} "
                      "before restarting.")
    layer = ""
    if result.get("stripped_keys"):
        names = ", ".join(result["stripped_keys"])
        layer = f" Removed {names} from the user settings file (values not shown)."
    effect = second_printer.routing_effect(choice, result.get("after"))
    report = second_printer.pre_restart_text(second_printer.pre_restart_report(
        [{"id": item} for item in result["printer_ids"]]))
    return True, (f"Saved. Restart required. {entry['name']} ({entry['id']}) was added to "
                  f"{result['path'].name}; the previous file is kept as {result['backup'].name}."
                  f"{secret}{layer} {effect} {report} "
                  "Restart Print Handy, not the printer firmware. "
                  "If activation fails, restore the backup. Nothing was restarted.")


def render(roster, *, form_token, notice=None, error=None, theme=shell.DEFAULT_THEME,
           screen_for=None, screen_touch=False, show_restore=False):
    """The Printers page: one card per printer, settings on the left
    and the printer screen itself on the right (#1720).

    The screen moved back under Printers here: for a Moonraker
    printer that publishes a screen (``screen_for`` answers, through
    the screen module's cached discovery), the right column carries
    the live still from the screen snapshot route, labeled as the
    printer's own display and linked to the full screen view; a
    printer that publishes none gets the explanation in its place.
    Without ``screen_for`` (a direct render in a test) every
    Moonraker printer's column carries the still — discovery decides
    on the real page, through the handler."""
    esc = _esc
    parts = []
    if notice:
        parts.append('<p class="notice">' + esc(notice).replace("\n", "<br>") + "</p>")
    if error:
        parts.append(f'<p class="error">{esc(error)}</p>')
    cards = []
    for entry in roster:
        pid = quote(str(entry["id"]), safe="")
        default = ' <span class="badge ok">Default printer</span>' if entry.get("default") else ""
        model = printers.MODELS.get(entry.get("model") or "")
        # The printer screen view (#1303) discovers its screen through
        # Moonraker, so only Moonraker printers carry the screen; the
        # full view itself explains when no screen is published.
        moonraker = model is not None and model.vendor.connection == "moonraker"
        # The screen is already embedded on this card; avoid a redundant
        # action competing with settings and spool links on narrow screens.
        screen_link = ""
        settings_col = (
            '<div class="printer-settings-col">'
            f'<h3>{esc(entry.get("name") or entry["id"])}{default}</h3>'
            f'<p class="mono">{esc(entry["id"])} · {esc(entry.get("model") or "")}</p>'
            f'<p><a class="button" href="/printer-settings?printer={pid}">Printer settings</a> '
            f'<a class="button" href="/spools/{pid}">Open spools</a>'
            f'{screen_link}</p></div>')
        if not moonraker:
            cards.append(f'<div class="card printer-card">{settings_col}</div>')
            continue
        published = True if screen_for is None else bool(screen_for(entry["id"]))
        if published and screen_touch:
            screen_col = (
                '<div class="printer-screen-col"><h3>Printer screen</h3>'
                f'<input type="hidden" id="printer-preview-csrf-{pid}" value="{_esc(form_token)}">'
                f'<div style="position:relative"><img data-printer-screen '
                f'data-touch-url="/printers/{pid}/screen/touch" '
                f'data-csrf-id="printer-preview-csrf-{pid}" '
                'role="button" tabindex="0" aria-keyshortcuts="Enter Space" '
                f'src="/api/printers/{pid}/screen/snapshot" '
                f'alt="Interactive printer screen of {esc(entry.get("name") or entry["id"])}" '
                'style="width:100%;display:block;touch-action:manipulation;cursor:pointer">'
                '<span class="printer-tap-marker" aria-hidden="true" style="display:none;'
                'position:absolute;width:22px;height:22px;border:3px solid #d22;border-radius:50%;'
                'box-sizing:border-box;transform:translate(-50%,-50%);pointer-events:none;'
                'box-shadow:0 0 0 5px #fff8"></span></div>'
                f'<p class="muted" id="printer-preview-note-{pid}" role="status" '
                'aria-live="polite">Tap to send one screen press. Drags and long presses are not sent.</p>'
                '<p class="muted">This is the printer\'s own display, not '
                'the bed camera. '
                f'<a href="/printers/{pid}/screen">Open the full printer '
                'screen view</a>.</p></div>')
        elif published:
            screen_col = (
                '<div class="printer-screen-col"><h3>Printer screen</h3>'
                f'<img data-printer-screen src="/api/printers/{pid}/screen/snapshot" '
                f'alt="Printer screen of {esc(entry.get("name") or entry["id"])}" '
                f'aria-describedby="printer-preview-note-{pid}">'
                f'<p class="muted" id="printer-preview-note-{pid}" role="status" '
                f'aria-live="polite">Preview only. Tap or click to learn how to open the full screen; '
                'this preview does not send touches to the printer.</p>'
                '<p class="muted">This is the printer\'s own display, not '
                'the bed camera. '
                f'<a href="/printers/{pid}/screen">Open the full printer '
                'screen view</a>.</p></div>')
        else:
            screen_col = (
                '<div class="printer-screen-col"><h3>Printer screen</h3>'
                '<p class="muted">No printer screen is published on this '
                'printer. '
                f'<a href="/printers/{pid}/screen">The screen view</a> '
                'says why.</p></div>')
        cards.append(
            '<div class="card printer-card"><div class="printer-layout">'
            f'{settings_col}{screen_col}</div></div>')
    parts.append("<h2>Printers</h2>" + ("".join(cards) or "<p>No printers configured.</p>"))
    options = "".join(
        f'<option value="{esc(key)}">{esc(model.label)}</option>'
        for key, model in sorted(printers.MODELS.items(), key=lambda kv: kv[1].label))
    parts.append(
        '<h2 id="add">Add a printer</h2>'
        '<p>Adds a printer to the settings file (a backup of the current file is kept). '
        'Existing printers are not changed. Secrets are never typed here.</p>'
        '<form method="post" action="/printers">'
        f'<input type="hidden" name="{CSRF_FIELD}" value="{esc(form_token)}">'
        '<div class="field"><label for="p-name">Name</label>'
        '<input id="p-name" name="name" required placeholder="e.g. Garage printer"></div>'
        '<div class="field"><label for="p-model">Model</label>'
        f'<select id="p-model" name="model" required><option value="">Pick a model</option>{options}'
        '</select></div>'
        '<div class="field"><label for="p-address">Address (optional)</label>'
        '<input id="p-address" name="address" placeholder="IP address or URL">'
        '<p class="help">Moonraker or OctoPrint printers take a URL; the others take an IP address.'
        ' Leave it empty to add the printer without a connection.</p></div>'
        '<div class="field"><label for="p-serial">Serial number (Bambu only)</label>'
        '<input id="p-serial" name="serial"></div>'
        '<fieldset class="field"><legend>Channel</legend>'
        '<label><input type="radio" name="routing" value="shared" required> '
        'One shared channel</label> '
        '<label><input type="radio" name="routing" value="dedicated"> '
        'A dedicated channel for this printer</label>'
        '<input id="p-channel" name="channel" placeholder="Existing channel id (dedicated only)">'
        '<p class="help">Shared: a new job in the current channel asks which printer, and an '
        'existing job stays on its printer. Dedicated: name a channel that already exists. '
        'Apply does not create a channel and does not change approvers.</p></fieldset>'
        '<button type="submit" name="stage" value="preview">Preview</button> '
        '<button type="submit" name="stage" value="apply" class="accent">Apply</button></form>'
        '<h2>Slot intake (optional)</h2>'
        '<p>Slot choices cannot be saved here yet. Submitting this form will not change '
        'slot assignments or reduce stock. Printer registration is not blocked.</p>'
        '<form method="post" action="/printers">'
        f'<input type="hidden" name="{CSRF_FIELD}" value="{esc(form_token)}">'
        '<input type="hidden" name="stage" value="slots">'
        '<div class="field"><label for="s-printer">Printer id</label>'
        '<input id="s-printer" name="slot_printer"></div>'
        '<div class="field"><label for="s-slot">Slot</label>'
        '<input id="s-slot" name="slot"></div>'
        '<div class="field"><label for="s-choice">Choice</label>'
        '<select id="s-choice" name="slot_choice">'
        '<option value="">Skip</option>'
        '<option value="existing">Existing spool</option>'
        '<option value="new">New spool</option>'
        '<option value="empty">Empty</option>'
        '<option value="unknown">Unknown</option></select></div>'
        '<div class="field"><label for="s-spool">Spool id (existing only)</label>'
        '<input id="s-spool" name="slot_spool"></div>'
        '<label><input type="checkbox" name="slot_confirm" value="yes"> '
        'Replace the spool already in this slot</label> '
        '<button type="submit">Check slot choice (not saved)</button></form>')
    if show_restore:
        parts.append(
            '<h2>Activation</h2>'
            '<p>Saved changes are waiting on a Print Handy restart. This is not a firmware update. '
            'If the new printer does not connect, restore the previous roster and routing.</p>'
            '<form method="post" action="/printers">'
            f'<input type="hidden" name="{CSRF_FIELD}" value="{esc(form_token)}">'
            '<button type="submit" name="stage" value="restore">Restore previous roster</button></form>')
    if any('data-printer-screen' in card for card in cards):
        # Refresh each embedded screen still in place (the screen
        # page's backoff pattern), so the Printers page shows the
        # live display, not the frame from when it was opened.
        parts.append(
            "<script>"
            "document.querySelectorAll('img[data-printer-screen]').forEach(function(img){"
            "var base=img.src.split('?')[0];var failures=0;"
            "var touchUrl=img.getAttribute('data-touch-url');"
            "var note=img.closest('.printer-screen-col').querySelector('[role=status]');"
            "function sendTap(clientX,clientY){"
            "var rect=img.getBoundingClientRect();if(!rect.width||!rect.height){return;}"
            "var x=Math.max(0,Math.min(799,Math.round((clientX-rect.left)/rect.width*800)));"
            "var y=Math.max(0,Math.min(479,Math.round((clientY-rect.top)/rect.height*480)));"
            "var marker=img.parentElement.querySelector('.printer-tap-marker');"
            "if(marker){marker.style.left=(x/800*100)+'%';marker.style.top=(y/480*100)+'%';marker.style.display='block';}"
            "if(!touchUrl){if(note){note.textContent=\"Preview only. No printer action was sent. Use the Open the full printer screen view link to interact.\";}return;}"
            "var csrf=document.getElementById(img.getAttribute('data-csrf-id'));if(note){note.textContent='Sending tap...';}"
            "fetch(touchUrl,{method:'POST',credentials:'same-origin',headers:{'Content-Type':'application/x-www-form-urlencoded'},body:'_csrf='+encodeURIComponent(csrf?csrf.value:'')+'&x='+x+'&y='+y})"
            ".then(function(r){return r.json();}).then(function(j){if(note){note.textContent=j.ok?(j.detail||'Tap sent.'):'Tap refused: '+(j.reason||'not sent');}if(j.ok){img.src=base+'?t='+Date.now();}})"
            ".catch(function(){if(note){note.textContent='Could not reach the Web UI; tap was not confirmed.';}});"
            "}"
            # Watch the whole document so a second finger outside the frame,
            # or a pointer that leaves and returns, cannot become a tap.
            "var gesture=null;"
            "document.addEventListener('pointerdown',function(e){if(gesture&&e.pointerId!==gesture.id){gesture=null;}},true);"
            "img.addEventListener('pointerdown',function(e){if(e.button!==0||!e.isPrimary){return;}"
            "gesture={id:e.pointerId,x:e.clientX,y:e.clientY,moved:false,started:Date.now()};});"
            "document.addEventListener('pointermove',function(e){if(gesture&&e.pointerId===gesture.id&&"
            "Math.hypot(e.clientX-gesture.x,e.clientY-gesture.y)>10){gesture.moved=true;}},true);"
            "img.addEventListener('pointercancel',function(e){if(gesture&&e.pointerId===gesture.id){gesture=null;}});"
            "img.addEventListener('pointerup',function(e){if(!gesture||e.pointerId!==gesture.id){return;}var g=gesture;gesture=null;"
            "if(g.moved||Date.now()-g.started>500||Math.hypot(e.clientX-g.x,e.clientY-g.y)>10){return;}sendTap(e.clientX,e.clientY);});"
            "img.addEventListener('keydown',function(e){if(e.key==='Enter'||e.key===' '){e.preventDefault();var r=img.getBoundingClientRect();sendTap(r.left+r.width/2,r.top+r.height/2);}});"
            "function next(){setTimeout(tick,Math.min(2000*Math.pow(2,failures),60000));}"
            "function tick(){if(document.hidden){next();return;}img.src=base+'?t='+Date.now();}"
            "img.onload=function(){failures=0;next();};"
            "img.onerror=function(){failures+=1;next();};"
            "});"
            "</script>")
    return shell.page("printers", "".join(parts), path="/printers", theme=theme,
                      heading="Printers")
