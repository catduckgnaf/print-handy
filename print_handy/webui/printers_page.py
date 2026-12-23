"""The Web UI Printers page (#875): the roster with per-printer actions,
and Add a printer.

Adding goes through :func:`print_handy.roster_write.add_printer`, the same
writer guided onboarding uses: the candidate file is validated by the real
settings loader, the previous file is backed up, the write is atomic, and
an existing printer is never dropped. Secrets (a Bambu access code, a
PrusaLink or OctoPrint API key, a stock Flashforge serial and check code)
are never typed here; the entry names the environment variable that
carries them, as onboarding does.
"""

from __future__ import annotations

from pathlib import Path
from urllib.parse import quote

from .. import printers
from ..bot.guided import _bambu_env_name, _octoprint_env_name, _prusa_env_name, _stock_env_names
from ..core import hardware_repair, print_name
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


def build_entry(form, roster, *, former=()):
    """The roster entry a submitted Add form describes, or ``(None, error)``.

    ``former`` is roster_write.former_ids: ids of removed printers whose state is
    still kept, which a new printer never gets.
    """
    def one(name):
        return ((form.get(name) or [""])[0]).strip()

    name, model_key, address = one("name"), one("model"), one("address")
    if not name:
        return None, "Give the printer a name."
    if model_key not in printers.MODELS:
        return None, "Pick the printer model from the list."
    from ..bot.guided import _derive_printer_id
    pid = _derive_printer_id(name, {entry["id"] for entry in roster} | set(former))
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
        elif conn == "octoprint":
            entry["octoprint_api_key_env"] = _octoprint_env_name(pid)
        elif conn == "flashforge_stock":
            entry["serial_env"], entry["check_code_env"] = _stock_env_names(pid)
    return entry, None


def _choice(form, name):
    return ((form.get(name) or [""])[0]).strip()


def _routed_entry(form, roster, environ):
    """The entry plus the channel choice, or ``(None, error)``."""
    from .. import roster_write
    from .. import second_printer
    from .. import settings

    try:
        current = settings.load(environ=environ)
    except settings.SettingsError:
        return None, "Could not load the current printer settings. Nothing was changed."
    entry, error = build_entry(form, roster, former=roster_write.former_ids(current))
    if entry is None:
        return None, error or "Nothing to add."
    choice = _choice(form, "routing")
    channel = _choice(form, "channel")
    routed, refusal = second_printer.route_from_settings(entry, choice, channel, current)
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
                result, before_ids=[row["id"] for row in result.get("before", roster)], choice=choice)
        except OSError:
            failures = second_printer.rollback_save(second_printer.roster_backups(result))
            if failures:
                names = ", ".join(Path(item["backup"]).name for item in failures)
                return False, ("Could not save activation state or restore every settings file. "
                               f"Do not restart Print Handy. Restore the backups: {names}.")
            return False, ("Could not save activation state. The previous settings were restored. "
                           "Nothing was restarted.")
    secret = ""
    names = [entry[key] for key in ("lan_access_code_env", "api_key_env", "octoprint_api_key_env",
                                    "serial_env", "check_code_env") if entry.get(key)]
    if len(names) == 1:
        secret = f" Put its secret in the environment variable {names[0]} before restarting."
    elif names:
        secret = (f" Put its secrets in the environment variables {' and '.join(names)} "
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


def carries_screen(entry):
    """True when this roster entry's card carries the printer screen.

    The printer screen view (#1303) discovers its screen through
    Moonraker, so only Moonraker printers carry the screen; the full
    view itself explains when no screen is published."""
    model = printers.MODELS.get(entry.get("model") or "")
    return model is not None and model.vendor.connection == "moonraker"


def render_readiness(rep):
    """One printer's readiness levels and the command for each missing fact (#2117).

    Read-only text: the commands are shown to copy, never run from the page. Every value is
    escaped. A printer that cannot slice yet, or that a stale held start is blocking, opens the
    block so the problem is not hidden.
    """
    esc = _esc
    marks = {"ok": ("badge ok", "Ready"), "missing": ("badge warn", "Needs attention"),
             "unknown": ("badge", "Not checked")}
    rows = []
    for level in rep["levels"]:
        css, word = marks[level["status"]]
        badge = f'<span class="{css}">{esc(word)}</span>'
        extra = f' <span class="muted">{esc(level["recovery"])}</span>' if level["recovery"] else ""
        rows.append(f'<li>{badge} <strong>{esc(level["label"])}</strong>: {esc(level["detail"])}{extra}</li>')
    facts = []
    for fact in rep["facts"]:
        if fact["status"] == "ok":
            facts.append(f'<li>{esc(fact["label"])}: {esc(fact["value"])} '
                         f'<span class="muted">(source {esc(fact["source"])})</span></li>')
        else:
            facts.append(f'<li>{esc(fact["label"])}: <strong>missing</strong> '
                         f'<span class="muted">({esc(fact["problem"])})</span><br>'
                         f'<code class="readiness-command">{esc(fact["command"])}</code></li>')
    body = ('<ul class="readiness-levels">' + "".join(rows) + "</ul>"
            '<ul class="readiness-facts">' + "".join(facts) + "</ul>")
    for calibration in hardware_repair.calibration_requirements_of(rep):
        body += f'<p class="muted">Calibration: {esc(hardware_repair.calibration_text(calibration))}</p>'
    body += ('<p class="muted">Read-only. Each command is a preview; add <code>--apply</code> to write it, '
             'then reload this page. Slot assignments are always kept.</p>')
    # A stale held start refuses every new print on this printer (#2234): say so on the
    # closed line and open the block, so a printer that can slice does not hide it.
    held = bool((rep.get("held_start") or {}).get("stale"))
    summary = "Readiness: can slice" if rep["slice_ready"] else "Readiness: cannot slice yet"
    if held:
        summary += ", and a held start is blocking new prints"
    return shell.render_disclosure(summary, body, open=held or not rep["slice_ready"],
                                   attrs=f' id="readiness-{esc(rep["printer_id"])}"')


def render(roster, *, form_token, notice=None, error=None, theme=shell.DEFAULT_THEME,
           screen_for=None, screen_touch=False, show_restore=False, live_by_id=None,
           readiness_by_id=None):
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
    live_by_id = live_by_id or {}
    readiness = readiness_by_id or {}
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
        moonraker = carries_screen(entry)
        screen_link = ""
        name = entry.get("name") or entry["id"]
        model_words = model.label if model is not None else ""
        # A label that only restates the name (or starts with it, as
        # "Flashforge AD5X (ZMod)" does) is not a second caption.
        repeats_name = bool(model_words) and (
            model_words == name or model_words.startswith(name)
            or name.startswith(model_words))
        model_line = (f'<p class="muted">{esc(model_words)}</p>'
                      if model_words and not repeats_name else "")
        live = live_by_id.get(entry["id"]) or live_by_id.get(str(entry["id"])) or {}
        status_line = ""
        if live:
            state = str(live.get("state") or "unavailable")
            words = {"printing": "Printing", "paused": "Paused", "idle": "Idle",
                     "standby": "Idle", "ready": "Ready", "operational": "Ready",
                     "complete": "Print complete", "error": "Print error",
                     "unavailable": "Unavailable"}.get(state, state.capitalize())
            status_line = f'<p class="job-line">{esc(words)}</p>'
            filename = live.get("filename") or ""
            last_job = live.get("last_job") or ""
            active = state in ("printing", "paused", "error")
            # The readable name shows; the printer's own file name stays on hover (#2039).
            # last_job is a record's title, so it resolves as one: a path or a generated
            # file name is cleaned, and a title such as "A/B bracket" keeps its slash.
            if filename and (active or not last_job):
                job = print_name.resolve(None, filename)
            else:
                job = print_name.resolve(last_job) if last_job else None
            on_hover = f' title="{esc(job.original)}"' if job else ""
            if filename and active:
                status_line += f'<p class="muted"{on_hover}>Current job: {esc(job.label)}</p>'
            elif job:
                status_line += f'<p class="muted"{on_hover}>Last job: {esc(job.label)}</p>'
            elif state == "unavailable" and live.get("detail"):
                status_line += f'<p class="muted">{esc(live["detail"])}</p>'
        settings_col = (
            '<div class="printer-settings-col">'
            f'<h3>{esc(name)}{default}</h3>'
            f'{model_line}{status_line}'
            + (render_readiness(readiness[entry["id"]]) if entry["id"] in readiness else "")
            + f'<p><a class="button" href="/printer-settings?printer={pid}">Printer settings</a> '
            f'<a class="button" href="/spools/{pid}">Open spools</a>'
            f'{screen_link}</p>'
            + shell.render_disclosure(
                "Advanced",
                f'<p class="mono">{esc(entry["id"])} · {esc(entry.get("model") or "")}</p>')
            + '</div>')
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
    parts.append("".join(cards) or "<p>No printers configured.</p>")
    options = "".join(
        f'<option value="{esc(key)}" data-connection="{esc(model.vendor.connection)}">'
        f'{esc(model.label)}</option>'
        for key, model in sorted(printers.MODELS.items(), key=lambda kv: kv[1].label))
    parts.append(
        '<h2 id="add">Add a printer</h2>'
        '<p>Adds a printer to the settings file (a backup of the current file is kept). '
        'Existing printers are not changed. Secrets are never typed here.</p>'
        '<form class="printer-add" method="post" action="/printers">'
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
        '<div class="field bambu-only"><label for="p-serial">Serial number</label>'
        '<input id="p-serial" name="serial" autocomplete="off"></div>'
        '<fieldset class="field"><legend>Channel</legend>'
        '<label><input type="radio" name="routing" value="shared" required> '
        'One shared channel</label> '
        '<label><input type="radio" name="routing" value="dedicated"> '
        'A dedicated channel for this printer</label>'
        '<input id="p-channel" name="channel" placeholder="Existing channel id (dedicated only)">'
        '<p class="help">Shared: a new job in the current channel asks which printer, and an '
        'existing job stays on its printer. Dedicated: use an existing channel the bot can access; '
        'the Web UI checks the ID format and existing claims, not access. '
        'Apply does not create a channel and does not change approvers.</p></fieldset>'
        '<button type="submit" name="stage" value="preview">Preview</button> '
        '<button type="submit" name="stage" value="apply" class="accent">Apply</button></form>'
        '<p>After activation, use the printer’s Spools page to manage filament assignments. '
        'Adding a printer does not assign filament or reduce stock.</p>')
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
