"""The picker configuration page (#286, stage 3): server-rendered HTML
over the stage 1 catalog and read/write API.

``GET /config`` renders one form built from
:mod:`print_handy.webui.catalog`: every field shows its effective value,
a provenance badge (which layer supplied it) and its help text, with the
control its kind calls for — a ``<select>`` picker wherever a choice set
exists, a checkbox for toggles, a bounded numeric input for numbers, a
text input otherwise. A field the environment overrides renders disabled
with that fact stated; it is never written.

Saving is two steps, and nothing is written by the first:

1. ``POST /config/preview`` parses only catalog fields, converts them by
   kind, diffs them against the effective values, validates the change
   set against the real settings loader (on a throwaway copy of the
   settings file, via :func:`print_handy.webui.config.write_changes`),
   and renders the exact ``old -> new`` list. Conversion and validation
   errors re-render the form with the error against the field — the
   settings validator's own message — and the file stays byte-identical.
2. ``POST /config/save`` with ``confirm=yes`` (the preview page's form)
   performs the write through the stage 1 write API: validated again,
   atomic, with the timestamped backup. The result page lists the keys
   that changed and states that a restart is required — settings are
   read once at process start, so no change here claims to be live.

With scripts on, edits are staged in the page instead: a sticky bar counts
them and offers Review, Discard and Save, and Save posts them together to
the same ``POST /config/save``, which answers JSON.

POST CSRF/auth (enforced by the server): the ``X-WebUI-Token`` header
(stage 2's rule) or the per-server form token embedded in every form as
``_csrf``. The form token is generated when the server starts, kept only
in memory, and is not the access token; on loopback with no access token
configured it is still required for every POST, so a random web page in
the operator's browser cannot post settings cross-origin.

No secret value is ever rendered: the catalog holds no secret fields,
and the access token never appears in a page (only the form token does).
"""
from __future__ import annotations

import html
import shutil
import tempfile
from pathlib import Path
from urllib.parse import quote

from . import access as access_module
from . import config as config_api
from . import shell
from .catalog import (GROUP_FILE_ONLY_NOTES, choice_label, choices_for,
                    config_page_visible, field_by_id,
                    unconfigured_chat_platforms)

CSRF_FIELD = "_csrf"
CONFIRM_FIELD = "confirm"
# The login form's token field (POST /login). The submitted value is
# compared against the access token by the server and is never rendered
# back into any page, logged, or stored.
LOGIN_TOKEN_FIELD = "token"
LOGIN_USER_FIELD = "username"
LOGIN_REMEMBER_FIELD = "remember"
# The walkthrough Login step's form fields. Passwords are hashed by
# webui.access and never rendered back. (Named SETUP_* from the retired
# /setup page, whose choices live on in that step.)
SETUP_CHOICE_FIELD = "choice"
SETUP_PASSWORD_FIELD = "password"
SETUP_CONFIRM_FIELD = "password_again"
SETUP_USER_FIELD = "username"
SETUP_OPEN_FIELD = "confirm_open"
# Hidden field on the confirm form listing the field ids the preview
# parsed; the save POST parses exactly those, no others.
FIELDS_FIELD = "_fields"
# The confirm form's "send my <service> key to <new host>" boxes (#1192):
# one value per catalog field id whose stored key the save moves.
REBIND_FIELD = "_rebind"
# Hidden field naming which page a POST /config/save comes from.
SURFACE_FIELD = "_surface"
SURFACE_SETTINGS = "settings"
SURFACE_PRINTER = "printer"
SURFACE_WALKTHROUGH = "walkthrough"
# The questions the operator said yes to, each repeated word for word.
CONFIRMED_FIELD = "_confirmed"
# Hidden field on the config form naming the section (sub-tab) the
# submit came from, so a preview error re-render returns to the same
# section instead of the first one.
SECTION_FIELD = "_section"
# Hidden field carrying the ?setup= chat platform reveal through a submit,
# so a revealed Telegram or Matrix section stays open on a re-render.
REVEAL_FIELD = "_setup"

# Page groups in render order: (catalog group name, heading). The
# headings follow the docs' grouping of the same settings.
GROUPS = (
    ("printers", "Printers"),
    ("platform", "Platform and chat"),
    ("spools", "Spoolman"),
    ("cost", "Print cost"),
    ("ai", "AI and models"),
    ("camera", "Camera, timelapse and images"),
    ("wrapped", "Wrapped"),
    ("slicing", "Slicing and delivery"),
    ("home_assistant", "Home Assistant"),
    ("notifications", "Notifications"),
    ("logging", "Logging"),
    ("webui", "Web UI"),
)

PROVENANCE_LABELS = {
    config_api.MODEL_DEFAULT: "model default",
    config_api.HOME_CONFIG: "home config",
    config_api.SETTINGS_FILE: "settings file",
    config_api.USER_FILE: "your settings file",
    config_api.ENVIRONMENT: "environment override",
    config_api.DEFAULT: "default",
}

_TRUTHY = {"true", "on", "1", "yes"}


def _esc(value):
    return html.escape(str(value), quote=True)


def _show(value):
    """A value as the pages display it: lists joined, booleans spelled,
    empty shown as (empty) so a diff never reads as a blank mystery."""
    if isinstance(value, (list, tuple)):
        return ", ".join(str(item) for item in value) or "(empty)"
    if value is True:
        return "true"
    if value is False:
        return "false"
    if value is None or value == "":
        return "(empty)"
    if isinstance(value, float) and value == int(value):
        return str(int(value))
    return str(value)


# ---------------------------------------------------------------- rendering

def _current(field, field_value, submitted):
    """The value a control should show: the submitted one when the form is
    being re-rendered after an error, else the effective value."""
    if submitted is None or field.id not in submitted:
        return field_value.value
    raw = submitted[field.id]
    if field.kind == "toggle":
        return any(str(v).strip().lower() in _TRUTHY for v in raw)
    if isinstance(field_value.value, (list, tuple)):
        return list(raw)
    return raw[0] if raw else ""


def _ordered_choices(field, choices):
    """Picker options are A–Z by the text on screen. The stored value is unchanged."""
    return sorted(choices, key=lambda choice: (choice_label(field, choice).casefold(), choice))


def _control(field, value, *, data, disabled):
    name = _esc(field.id)
    dis = " disabled" if disabled else ""
    if field.kind == "toggle":
        checked = " checked" if value else ""
        return (f'<input type="checkbox" id="f-{name}" name="{name}" '
                f'value="true"{checked}{dis}>')
    if field.kind == "picker":
        choices = _ordered_choices(field, [str(choice) for choice in choices_for(field, data=data)])
        if isinstance(value, (list, tuple)):
            selected = {str(item) for item in value}
            options = "".join(
                f'<option value="{_esc(choice)}"{" selected" if choice in selected else ""}>'
                f'{_esc(choice_label(field, choice))}</option>' for choice in choices)
            size = min(max(len(choices), 2), 8)
            return (f'<select id="f-{name}" name="{name}" multiple size="{size}"{dis}>'
                    f'{options}</select>')
        current = ("" if value is None
                   else f"{value:g}" if isinstance(value, float)
                   else str(value))
        if current and current not in choices:
            choices = [current, *choices]  # show the real value, never a silent substitute
        choices = _ordered_choices(field, choices)
        options = "".join(
            f'<option value="{_esc(choice)}"{" selected" if choice == current else ""}>'
            f'{_esc(choice_label(field, choice))}</option>' for choice in choices)
        return f'<select id="f-{name}" name="{name}"{dis}>{options}</select>'
    if field.kind == "number":
        attrs = ""
        if field.minimum is not None:
            attrs += f' min="{field.minimum:g}"'
        if field.maximum is not None:
            attrs += f' max="{field.maximum:g}"'
        text = "" if value is None or value == "" else _show(value)
        return (f'<input type="number" id="f-{name}" name="{name}" '
                f'value="{_esc(text)}" step="any"{attrs}{dis}>')
    return (f'<input type="text" id="f-{name}" name="{name}" '
            f'value="{_esc("" if value is None else value)}"{dis}>')


def _form_value(value):
    """A value as parse_form reads it back: raw, never the display text
    (_show's "(empty)" would come back as a real value and fail to save)."""
    if value is None or value is False:
        return ""
    if value is True:
        return "true"
    if isinstance(value, float) and value == int(value):
        return str(int(value))
    return str(value)


def _hidden_inputs(field, value):
    """A field the page does not show for this model, kept in the form so a
    save does not clear it: one input per list item, raw values otherwise."""
    name = _esc(field.id)
    items = value if isinstance(value, (list, tuple)) else [value]
    return "".join(f'<input type="hidden" name="{name}" value="{_esc(_form_value(item))}">'
                   for item in items)


def _field_row(field_value, *, data, errors, submitted, reveal=None):
    field = field_value.field
    if not config_page_visible(field, data, reveal=reveal):
        # An errored field is never hidden: its message must be on screen.
        if not (errors and field.id in errors):
            return _hidden_inputs(field, _current(field, field_value, submitted))
    disabled = field_value.overridden
    badge = PROVENANCE_LABELS.get(field_value.provenance, field_value.provenance)
    label_html = (
        f'{_esc(field.label)} '
        f'<span class="badge{" warn" if disabled else ""}">'
        f'{"Locked: " if disabled else ""}{_esc(badge)}</span>'
    )
    extra_html = (
        '<p class="note">Overridden by the environment '
        f'(PRINT_HANDY__{field.section.upper()}__{field.key.upper()}): change or unset that variable instead — this field '
        'is not written to the settings file.</p>'
        if disabled else ""
    )
    if getattr(field, "danger", ""):
        extra_html += f'<p class="danger">{_esc(field.danger)}</p>'
    return shell.render_field(
        label_html,
        _control(field, _current(field, field_value, submitted),
                 data=data, disabled=disabled),
        help_text=field.help or "",
        error_text=(errors or {}).get(field.id) or "",
        extra_html=extra_html,
        label_for=f"f-{field.id}",
        field_id=f"row-{field.id}",
        attrs=f'data-level="{_esc(field.level)}"',
    )


def _page(title, body, *, theme=shell.DEFAULT_THEME, path="", chrome=True):
    """Every page renders through the one shell (#813): shared stylesheet,
    header chrome and theme. Login passes ``chrome=False`` — there
    is no navigation to offer before access exists."""
    return shell.page(title, body, path=path, theme=theme, chrome=chrome)


def render_login_page(error=None, password=False, *, username=False,
                      theme=shell.DEFAULT_THEME):
    """The GET /login page: a single password field for the access token.

    A browser cannot send the ``X-WebUI-Token`` header, so this form is
    how a person signs in: a correct POST /login earns a session cookie
    (see server.py). ``error`` is a fixed message chosen by the server;
    the submitted token is never reflected here. ``password`` is true
    when the credential is the password chosen in the walkthrough;
    ``username`` is true when a saved username is checked (#875).
    The username field itself renders in every mode (#1720), named
    and autocompleted so a browser or password manager can save and
    fill the pair: without a username field to save against, token
    mode was never offered a save.
    """
    remembered = (' This browser stays signed in for 12 hours; tick '
                  '<strong>Keep me signed in on this browser</strong> below to '
                  'stay signed in for 30 days, including across server restarts.</p>')
    if password:
        intro = ('<p>Sign in with the username and password chosen during setup. '
                 'Your browser can remember them.' + remembered)
    else:
        intro = ('<p>This Web UI is protected by an access token (the value of the '
                 'environment variable the <code>[webui] access_token_env</code> '
                 'setting names). Enter it once.' + remembered)
    parts = [intro]
    if error:
        parts.append(f'<p class="error">{_esc(error)}</p>')
    label = "Password" if password else "Access token"
    # Every mode carries the username field (#1720): a browser or
    # password manager saves a credential against a username, so token
    # mode, which has none, was never offered a save and the token had
    # to be typed on every visit. matches_login accepts any name with
    # the token, exactly as its docstring promises, so the field is
    # optional there and required only when a saved username is checked.
    user_required = " required" if username else ""
    user_row = (f'<p><label for="f-{LOGIN_USER_FIELD}">Username</label> '
                f'<input type="text" id="f-{LOGIN_USER_FIELD}" name="{LOGIN_USER_FIELD}" '
                'autocomplete="username" autocapitalize="none" spellcheck="false"'
                f'{user_required}></p>')
    parts.append(
        f'<form method="post" action="/login">{user_row}'
        f'<p><label for="f-{LOGIN_TOKEN_FIELD}">{label}</label> '
        f'<input type="password" id="f-{LOGIN_TOKEN_FIELD}" '
        f'name="{LOGIN_TOKEN_FIELD}" autocomplete="current-password" required></p>'
        f'<p><input type="checkbox" id="f-{LOGIN_REMEMBER_FIELD}" '
        f'name="{LOGIN_REMEMBER_FIELD}" value="on"> '
        f'<label for="f-{LOGIN_REMEMBER_FIELD}">Keep me signed in on this '
        'browser</label></p>'
        '<p><button type="submit">Log in</button></p></form>')
    return _page("log in", "".join(parts), theme=theme, path="/login", chrome=False)


def login_rows(submitted_username="", *, required):
    """Username, password and confirmation inputs for choosing a login.

    Used by the walkthrough's Login step. Standard names and
    autocomplete hints let a browser or password manager offer to save
    the pair. Passwords are never echoed back; only the username is.

    The walkthrough passes ``required=False`` — its Login step documents
    leaving the fields empty to keep the current login, and removing the
    login via its checkbox, both of which browser validation on required
    fields would refuse before the form is sent."""
    minimum = access_module.MIN_PASSWORD_LENGTH
    req = " required" if required else ""
    return (
        f'<p><label for="f-{SETUP_USER_FIELD}">Username</label> '
        f'<input type="text" id="f-{SETUP_USER_FIELD}" name="{SETUP_USER_FIELD}" '
        f'value="{_esc(submitted_username)}" autocomplete="username" '
        'autocapitalize="none" spellcheck="false" '
        f'maxlength="{access_module.MAX_USERNAME_LENGTH}"{req}></p>'
        f'<p><label for="f-{SETUP_PASSWORD_FIELD}">Password</label> '
        f'<input type="password" id="f-{SETUP_PASSWORD_FIELD}" name="{SETUP_PASSWORD_FIELD}" '
        f'autocomplete="new-password" minlength="{minimum}"{req}></p>'
        f'<p><label for="f-{SETUP_CONFIRM_FIELD}">Password again</label> '
        f'<input type="password" id="f-{SETUP_CONFIRM_FIELD}" name="{SETUP_CONFIRM_FIELD}" '
        f'autocomplete="new-password"{req}></p>'
        f'<p class="hint">{_esc(access_module.PASSWORD_HINT)}</p>')


_CONFIG_SCRIPT = """<script>(function(){
var form=document.querySelector('form.config-form');if(!form)return;
var sectionInput=form.querySelector('input[name="_section"]');
var tabs=document.querySelectorAll('.config-tabs a[data-section]');
var picker=document.querySelector('.section-picker select');
var restartSetup=document.querySelector('[data-restart-setup]');
function show(name){
  form.querySelectorAll('.config-group[data-section]').forEach(function(g){g.hidden=g.dataset.section!==name;});
  tabs.forEach(function(t){if(t.dataset.section===name)t.setAttribute('aria-current','page');else t.removeAttribute('aria-current');});
  if(picker)picker.value=name;
  if(sectionInput)sectionInput.value=name;
  if(restartSetup)restartSetup.hidden=name!=='printers';
  history.replaceState(null,'','/config?section='+encodeURIComponent(name));
}
tabs.forEach(function(tab){tab.addEventListener('click',function(event){
  if(event.metaKey||event.ctrlKey||event.shiftKey||event.button)return;
  event.preventDefault();show(tab.dataset.section);
});});
if(picker)picker.addEventListener('change',function(){show(picker.value);});
form.addEventListener('show-section',function(event){show(event.detail);});
})();</script>"""


# Staged edits, shared by the Settings page and the printer editor: a form
# marked data-staged writes nothing until Save. "changed" posts only the
# edited fields (named in _fields), "all" posts the whole form. Everything
# goes to the one save endpoint, which answers JSON here: refusals land on
# their own rows, and a question (409) is asked before it is posted again.
_STAGED_SCRIPT = """<script>(function(){
var form=document.querySelector('form[data-staged]');if(!form)return;
var bar=form.querySelector('.staged-bar'),count=bar.querySelector('.staged-count');
var list=bar.querySelector('.staged-review'),actions=bar.querySelector('.staged-actions');
var banner=document.querySelector('.restart-needed'),saved=new Map();
function controls(){return Array.prototype.filter.call(form.elements,function(el){
  return el.name&&el.name.charAt(0)!=='_'&&el.type!=='hidden'&&el.tagName!=='BUTTON'&&!el.disabled;});}
function options(el){return Array.prototype.slice.call(el.selectedOptions);}
function values(el){
  if(el.type==='checkbox')return el.checked?[el.value]:[];
  if(el.tagName==='SELECT')return options(el).map(function(o){return o.value;});
  return [el.value];
}
function shown(el){
  if(el.type==='checkbox')return el.checked?'On':'Off';
  if(el.tagName==='SELECT')return options(el).map(function(o){return o.textContent;}).join(', ')||'(empty)';
  return el.value||'(empty)';
}
function remember(el){saved.set(el,{key:JSON.stringify(values(el)),values:values(el),shown:shown(el)});}
function isStaged(el){return saved.has(el)&&JSON.stringify(values(el))!==saved.get(el).key;}
function staged(){return controls().filter(isStaged);}
function restore(el){
  var old=saved.get(el).values;
  if(el.type==='checkbox')el.checked=old.length>0;
  else if(el.tagName==='SELECT'){
    if(!el.multiple&&!old.length)el.selectedIndex=-1;
    Array.prototype.forEach.call(el.options,function(o){o.selected=old.indexOf(o.value)>=0;});
  }else el.value=old[0];
}
function rowOf(el){return el.closest('.field')||el.parentNode;}
function labelOf(el){
  if(el.getAttribute('aria-label'))return el.getAttribute('aria-label');
  var label=el.labels&&el.labels[0];if(!label)return el.name;
  label=label.cloneNode(true);label.querySelectorAll('.badge').forEach(function(b){b.remove();});
  return label.textContent.trim();
}
function status(row,text,kind){
  var s=row.querySelector(':scope > .save-state');
  if(!s){s=document.createElement('span');s.className='save-state';s.setAttribute('role','status');row.appendChild(s);}
  s.textContent=text;s.dataset.kind=kind||'';
}
function review(edits){
  list.textContent='';
  edits.forEach(function(el){
    var item=document.createElement('li'),danger=rowOf(el).querySelector('.danger');
    item.textContent=labelOf(el)+': '+saved.get(el).shown+' \u2192 '+shown(el);
    if(danger){var p=document.createElement('p');p.className='danger';p.textContent=danger.textContent;item.appendChild(p);}
    list.appendChild(item);
  });
}
function refresh(message,kind){
  var edits=staged(),n=edits.length;
  count.textContent=[message||'',n?n+(n===1?' unsaved change':' unsaved changes'):''].filter(Boolean).join(' ');
  count.dataset.kind=kind||'';
  bar.hidden=!n&&!message;actions.hidden=!n;
  if(!n)toggleReview(false);
  review(edits);
}
function toggleReview(open){
  list.hidden=!open;bar.querySelector('[data-staged-action="review"]').setAttribute('aria-expanded',String(open));
}
function reveal(row){
  var group=row.closest('.config-group[data-section]'),fold=row.closest('details');
  if(group&&group.hidden)form.dispatchEvent(new CustomEvent('show-section',{detail:group.dataset.section}));
  if(fold)fold.open=true;
  row.hidden=false;row.scrollIntoView({block:'center'});
}
function requestBody(edits,confirmed){
  var body=new URLSearchParams();
  if(form.dataset.staged==='all')new FormData(form).forEach(function(value,key){body.append(key,value);});
  else{
    ['_csrf','_surface'].forEach(function(key){body.append(key,form.elements[key].value);});
    body.append('_fields',edits.map(function(el){return el.name;}).join(','));
    edits.forEach(function(el){values(el).forEach(function(value){body.append(el.name,value);});});
  }
  confirmed.forEach(function(question){body.append('_confirmed',question);});
  return body;
}
function refused(edits,answer){
  var errors=answer.errors||{},first=null,rest=[];
  Object.keys(errors).forEach(function(id){
    var row=document.getElementById('row-'+id);
    if(!row){rest.push(errors[id]);return;}
    status(row,errors[id],'error');first=first||row;
  });
  if(answer.error||answer.reason)rest.push(answer.error||answer.reason);
  if(first)reveal(first);
  refresh(['Nothing was saved.'].concat(rest).join(' '),'error');
}
function save(confirmed){
  var edits=staged();if(!edits.length||form.inert)return;
  var body=requestBody(edits,confirmed);
  edits.forEach(function(el){status(rowOf(el),'Unsaved','');});
  form.inert=true;refresh('Saving\u2026','busy');
  fetch('/config/save',{method:'POST',body:body,credentials:'same-origin',headers:{Accept:'application/json'}})
  .then(function(r){return r.json().then(function(j){return j;},function(){
    return {error:'The Web UI refused the save ('+r.status+'). Sign in again or reload the page; a reload drops these edits.'};});})
  .then(function(j){
    form.inert=false;
    if(j.confirm){
      if(window.confirm(j.confirm.join('\\n\\n')+'\\n\\nSave anyway?'))save(j.confirm);
      else refresh('Nothing was saved.','');
      return;
    }
    if(!j.ok){refused(edits,j);return;}
    edits.forEach(function(el){remember(el);status(rowOf(el),'Saved','ok');});
    refresh((j.changed?'Saved. Restart Print Handy to apply your changes.':'Nothing to save: these values are already set.')
      +(j.warnings||[]).map(function(w){return ' '+w;}).join(''),'ok');
    if(j.changed&&banner)banner.hidden=false;
  })
  .catch(function(){form.inert=false;refresh('Not saved: the Web UI did not answer. Try again.','error');});
}
function edited(event){
  var el=event.target;if(!saved.has(el))return;
  status(rowOf(el),isStaged(el)?'Unsaved':'','');refresh();
}
controls().forEach(remember);
form.addEventListener('input',edited);form.addEventListener('change',edited);
form.addEventListener('submit',function(event){event.preventDefault();save([]);});
bar.addEventListener('click',function(event){
  var button=event.target.closest('[data-staged-action]');if(!button)return;
  var action=button.dataset.stagedAction;
  if(action==='save')save([]);
  if(action==='review')toggleReview(list.hidden);
  if(action==='discard'){staged().forEach(function(el){restore(el);status(rowOf(el),'','');});refresh();}
});
window.addEventListener('beforeunload',function(event){if(staged().length)event.preventDefault();});
})();</script>"""


def staged_bar(no_script_button):
    """The sticky save bar of a staged form, plus its submit button for a
    browser without scripts. Goes last inside the form."""
    def button(label, action, kind, attrs=""):
        return shell.render_button(label, kind=kind, type="button",
                                   attrs=f'data-staged-action="{action}"{attrs}')
    return ('<div class="staged-bar" role="region" aria-label="Unsaved changes" hidden>'
            '<ul class="staged-review" id="staged-review" hidden></ul>'
            '<p class="staged-count" role="status"></p>'
            '<div class="staged-actions">'
            + button("Review", "review", "secondary",
                     ' aria-expanded="false" aria-controls="staged-review"')
            + button("Discard", "discard", "secondary")
            + button("Save", "save", "accent")
            + f'</div></div><noscript><div class="staged-bar">{no_script_button}</div></noscript>')


RESTART_NOTICE = ('<p class="notice restart-needed" hidden>Saved. Restart Print Handy to '
                  'apply your changes.</p>')


def _section_key(name):
    """A group's sub-tab identity: a group with an empty or missing name
    is the "other" tab. The tab links, the section list and the error
    fallback must all key on this, or such a group can never be shown —
    its link points at ?section=other while the raw name never matches.
    """
    return name or "other"


def render_config_page(field_values, *, data, form_token, errors=None,
                       submitted=None, notice=None, theme=shell.DEFAULT_THEME,
                       section=None, reveal=None):
    """The GET /config form (also the error/notice re-render target).

    Side sub-tabs (settings restructure stage 3): exactly one section's
    fields render as controls, selected server-side by ``section`` (the
    ?section= query parameter; the first section when absent or
    unknown; the first errored field's section when ``errors`` names a
    field, so an error re-render is never hidden behind another tab).
    Every other section's fields ride along as hidden inputs
    in the same single form — the save model is unchanged from the
    all-sections page: one form, one preview, one confirm, and a field
    the page does not show keeps its current value because it is still
    submitted, exactly like a field hidden for this printer model.
    """
    by_group = {}
    for field_value in field_values:
        by_group.setdefault(_section_key(field_value.field.group),
                            []).append(field_value)
    parts = [
        '<p class="config-intro">Nothing is written until you save. A save runs '
        'the same checks Print Handy runs at startup, and takes effect after a '
        '<strong>restart</strong> of Print Handy (or the container). Settings '
        'live in the settings file; comments in a hand-edited file may not '
        'survive a save.</p>',
        RESTART_NOTICE,
    ]
    if notice:
        parts.append(f'<p class="notice">{_esc(notice)}</p>')
    general = (errors or {}).get("_general")
    if general:
        parts.append(f'<p class="error">{_esc(general)}</p>')
    known = {name for name, _heading in GROUPS}
    sections = [(name, heading, by_group[name]) for name, heading in GROUPS
                if by_group.get(name)]
    sections += [(name, "Other" if name == "other" else name, rows)
                 for name, rows in by_group.items()
                 if name not in known]  # a group this page does not know yet
    names = [name for name, _heading, _rows in sections]
    selected = section if section in names else None
    if errors:
        # An error re-render lands on the section holding the first
        # errored field, so the message is on screen, not behind a tab.
        # This outranks the posted section: a browser submit always
        # posts _section for the tab it was on, so without precedence
        # an error blamed on another tab's field (a cross-field
        # validator result, a hand-edited file value) renders nowhere —
        # the errored row exists on the posting tab only as a hidden
        # input the user cannot edit.
        group_of = {fv.field.id: _section_key(fv.field.group)
                    for fv in field_values}
        for field_id in errors:
            key = group_of.get(field_id)
            if key is None:
                field = field_by_id(field_id)
                key = _section_key(field.group) if field is not None else None
            if key is not None and key in names:
                selected = key
                break
    if selected is None:
        selected = names[0] if names else None
    # Sub-tabs: one link per section, each a server-side selection
    # (/config?section=<name>) the walkthrough and error pages can
    # target; the shown section also keeps its group-<name> anchor id.
    # A narrow screen shows the same choice as one select instead of the list
    # (shell.CSS shows exactly one of the two).
    parts.insert(0, '<div class="config-layout"><div class="config-side">'
                 '<label class="field" for="field-search">Search settings '
                 '<input id="field-search" type="search" autocomplete="off"></label>'
                 '<form method="get" action="/config" class="section-picker">'
                 '<label for="section-picker">Section</label>'
                 '<select id="section-picker" name="section" autocomplete="off">'
                 + "".join(
                     f'<option value="{_esc(name)}"'
                     + (" selected" if name == selected else "")
                     + f'>{_esc(heading)}</option>'
                     for name, heading, _rows in sections)
                 + '</select><noscript><button type="submit">Show</button></noscript></form>'
                 '<nav class="pills config-tabs" aria-label="Settings sections">'
                 + "".join(
                     f'<a href="/config?section={quote(name, safe="")}" '
                     f'data-section="{_esc(name)}"'
                     + (' aria-current="page"' if name == selected else "")
                     + f'>{_esc(heading)}</a>'
                     for name, heading, _rows in sections)
                 + '</nav></div><div class="config-main">')
    parts.append('<form method="post" action="/config/preview" class="config-form" '
                 'data-staged="changed" autocomplete="off">'
                 f'<input type="hidden" name="{SURFACE_FIELD}" value="{SURFACE_SETTINGS}">'
                 f'<input type="hidden" name="{CSRF_FIELD}" value="{_esc(form_token)}">'
                 f'<input type="hidden" name="{SECTION_FIELD}" '
                 f'value="{_esc(selected or "")}">'
                 + (f'<input type="hidden" name="{REVEAL_FIELD}" '
                    f'value="{_esc(reveal)}">' if reveal else ""))
    for name, heading, rows in sections:
        # Every section renders as real controls; the inactive ones are
        # hidden and the tabs switch them in the browser, so changing
        # section is instant and never reloads or scrolls the page. Hidden
        # controls are still form controls: the no-script whole-form save
        # resubmits their current values, which are no change.
        parts.append(f'<section class="config-group" id="group-{_esc(name)}" '
                     f'data-section="{_esc(name)}"'
                     + ("" if name == selected else " hidden")
                     + f"><h2>{_esc(heading)}</h2>")
        if name == "printers":
            parts.append('<p><a href="/printer-settings">Printer settings</a> '
                         'edits one printer. The fields here are the shared defaults.</p>')
        basic, advanced = [], []
        for fv in rows:
            row_html = _field_row(fv, data=data, errors=errors, submitted=submitted,
                                  reveal=reveal)
            if 'data-level="advanced"' in row_html:
                advanced.append(row_html)
            else:
                basic.append(row_html)
        parts.extend(basic)
        if advanced:
            parts.append(shell.render_disclosure(
                "Show advanced settings", "".join(advanced),
                attrs='class="advanced-settings"'))
        if name == "platform":
            # Stage 4 reveal rows: a chat platform the rule hides gets a
            # named way in, so first-time setup stays reachable.
            for platform in unconfigured_chat_platforms(data):
                if reveal == platform:
                    continue
                label = "Telegram" if platform == "telegram" else "Matrix"
                parts.append(
                    f'<p class="setup-reveal">{label} is not set up. '
                    f'<a href="/config?section=platform&setup={platform}">'
                    f'Set up {label}</a></p>')
        if name == "logging":
            # The sanitized diagnostics download (#1719): one file to
            # attach to an issue, built by diagnostics_bundle and
            # sanitized before it is served — no tokens, keys or
            # passwords. A plain download link, not a form field: it
            # changes no setting.
            parts.append(shell.render_disclosure(
                "Diagnostics",
                '<p>Download a sanitized diagnostic '
                'file to attach to an issue: versions, a redacted '
                'summary of these settings, the doctor output and a '
                'bounded log tail. Tokens, keys, passwords, addresses '
                'and local paths are removed before the file is '
                'built.</p><p>'
                + shell.render_button(
                    "Download diagnostics",
                    kind="secondary",
                    href="/diagnostics/download",
                    attrs="download",
                )
                + "</p>",
                open=True,
            ))
        note = GROUP_FILE_ONLY_NOTES.get(name)
        if note:
            parts.append(f'<p class="file-only-note">{_esc(note)}</p>')
        parts.append("</section>")
    # Without scripts nothing can be staged in the page, so it keeps the
    # reviewed whole-form save: preview, then confirm.
    parts.append(staged_bar(shell.render_button('Review and save changes', kind='accent'))
                 + '</form></div></div>')
    # Restart setup lives under Printers only (#1718): the block is
    # rendered once, hidden unless the Printers section is the selected
    # one, and the config script above unhides it only for that section.
    parts.append(
        '<div data-restart-setup'
        + ("" if selected == "printers" else " hidden") + '>'
        '<h2 id="restart-setup">Setup</h2><form method="post" action="/walkthrough">'
        f'<input type="hidden" name="{CSRF_FIELD}" value="{_esc(form_token)}">'
        '<input type="hidden" name="action" value="restart">'
        '<p>Run the guided setup again from the first step. Nothing is reset: '
        'every step starts from the current settings.</p>'
        + shell.render_button('Restart setup', kind='secondary') + '</form></div>')
    parts.append(_CONFIG_SCRIPT + _STAGED_SCRIPT)
    parts.append(
        '<script>(function(){var q=document.getElementById("field-search");'
        'if(!q){return;}q.addEventListener("input",function(){'
        'var needle=q.value.trim().toLowerCase();'
        'document.querySelectorAll("[data-level]").forEach(function(row){'
        'var show=!needle||row.textContent.toLowerCase().indexOf(needle)>=0;'
        'row.hidden=!show;});'
        'document.querySelectorAll("details.advanced-settings").forEach(function(d){'
        'if(needle){d.open=true;}});'
        # A search covers every section, basic and advanced: each section
        # with a match shows while there is a needle, and clearing it goes
        # back to the one selected section.
        'var current=document.querySelector(".config-form input[name=\\"_section\\"]");'
        'document.querySelectorAll(".config-group[data-section]").forEach(function(g){'
        'g.hidden=needle?!g.querySelector("[data-level]:not([hidden])")'
        ':!!current&&g.dataset.section!==current.value;});});})();</script>')
    return _page("settings", "".join(parts), theme=theme, path="/config")


def render_preview_page(entries, submitted, *, form_token, theme=shell.DEFAULT_THEME,
                        warnings=(), section=None, reveal=None, rebinds=()):
    """The diff preview: exact (field, old, new) rows plus the confirm form.

    ``section`` is the sub-tab the preview was posted from; the confirm
    form reposts it as _section so a save re-render lands back on that
    tab (an errored field's own tab still outranks it — see
    render_config_page). ``reveal`` is the ?setup= chat platform, reposted
    as _setup so a save re-render keeps that platform's fields open.

    ``entries`` is [(field, old, new)]; ``submitted`` carries the raw form
    values the confirm form reposts as hidden inputs, so what is confirmed
    is byte-for-byte what was previewed. ``warnings`` are plain-language
    notices about the change set itself (not refusals), shown above the
    diff so they are read before the save is confirmed. ``rebinds`` are
    the changes that would send a stored service key to a new host
    (#1192): each gets an unticked confirmation box, and the save is
    refused unless it is ticked.
    """
    table_rows = [
        ((f"{_esc(field.label)} ({_esc(field.id)})", 'class="wrap-anywhere"'),
         (_esc(_show(old)), 'class="wrap-anywhere"'),
         (_esc(_show(new)), 'class="wrap-anywhere"'))
        for field, old, new in entries
    ]
    hidden = [f'<input type="hidden" name="{CSRF_FIELD}" value="{_esc(form_token)}">',
              f'<input type="hidden" name="{SURFACE_FIELD}" value="{SURFACE_SETTINGS}">',
              f'<input type="hidden" name="{CONFIRM_FIELD}" value="yes">',
              f'<input type="hidden" name="{FIELDS_FIELD}" '
              f'value="{_esc(",".join((submitted or {}).keys()))}">']
    if section:
        hidden.append(f'<input type="hidden" name="{SECTION_FIELD}" '
                      f'value="{_esc(section)}">')
    if reveal:
        hidden.append(f'<input type="hidden" name="{REVEAL_FIELD}" '
                      f'value="{_esc(reveal)}">')
    # The whole parsed form state rides along, not just the changed keys:
    # the confirm POST parses exactly the fields the preview parsed (the
    # FIELDS_FIELD list), so an absent toggle or multi-select there means
    # "submitted empty", never "not part of this save". A toggle submitted
    # unchecked has no raw value; its hidden input spells the false out.
    # An emptied multi-select emits no hidden input at all — its presence
    # in FIELDS_FIELD is what carries the empty list.
    for field_id, raws in (submitted or {}).items():
        if not raws:
            field = field_by_id(field_id)
            if field is not None and field.kind == "toggle":
                hidden.append(f'<input type="hidden" name="{_esc(field_id)}" '
                              'value="false">')
            continue
        for raw in raws:
            hidden.append(f'<input type="hidden" name="{_esc(field_id)}" '
                          f'value="{_esc(raw)}">')
    return _page("review changes", "".join([
        "".join(f'<p class="notice">{_esc(warning)}</p>' for warning in warnings),
        '<p>Nothing has been written yet. Saving writes only these keys to '
        'the settings file (a timestamped backup of the current file is '
        'kept), and every change needs a restart to take effect.</p>',
        shell.render_table(("Setting", "Current", "New"), table_rows, scroll=False),
        (('<h2>Before you save</h2><ul>'
          + "".join(f'<li>{_esc(field.label)}: {_esc(field.danger)}</li>'
                    for field, _old, _new in entries if getattr(field, "danger", ""))
          + "</ul>") if any(getattr(field, "danger", "") for field, _o, _n in entries) else ""),
        '<form method="post" action="/config/save">', "".join(hidden),
        "".join(
            f'<p class="notice">This change moves the {_esc(move.service)} address from '
            f'{_esc(move.old_host)} to {_esc(move.new_host)}. Your stored '
            f'{_esc(move.service)} key is sent only to {_esc(move.old_host)}; the save is '
            'refused unless you confirm the new host.<br>'
            f'<label><input type="checkbox" name="{REBIND_FIELD}" '
            f'value="{_esc(move.setting)}"> {_esc(move.confirmation)}</label></p>'
            for move in rebinds),
        '<p>' + shell.render_button('Save changes', kind='accent') + ' '
        '<a href="/config">Back to the form</a></p></form>',
    ]), theme=theme, path="/config")


def render_result_page(changed, *, warnings=None, theme=shell.DEFAULT_THEME):
    """The post-save page: the keys write_changes actually changed.

    ``warnings`` is the save's tolerated closed-table violations, as
    ``"[section] key"`` names (config.last_write_warnings()); when it
    is None the most recent write's warnings are read from there. Each
    tolerated key gets one line naming it and saying the next restart
    will fail until it is removed: the save left the key in the file,
    and the settings loader refuses it, so a restart that the page
    itself tells the operator to make would otherwise come as a
    surprise refusal to boot. Names only, never values."""
    if warnings is None:
        warnings = config_api.last_write_warnings()
    if changed:
        listing = "".join(f"<li>{_esc(section)}.{_esc(key)}</li>"
                          for section, key in changed)
        body = (f"<p>Saved to the settings file:</p><ul>{listing}</ul>"
                "<p><strong>Restart required:</strong> settings are read once "
                "at process start, so restart Print Handy (or the container) "
                "for these changes to take effect. Nothing was applied "
                "live.</p>")
    else:
        body = "<p>Nothing changed: the settings file already held these values.</p>"
    if warnings:
        lines = "".join(
            f"<li>{_esc(name)} is still in the settings file: the next "
            "restart will fail until it is removed.</li>"
            for name in warnings)
        body += (f'<ul class="error">{lines}</ul>')
    return _page("settings saved", body +
                 '<p><a href="/config">Back to settings</a></p>',
                 theme=theme, path="/config")


# ------------------------------------------------------------------ parsing

def _parse_number(field, text):
    if not text:
        return None, f"{field.label}: enter a number."
    try:
        value = int(text)
    except ValueError:
        try:
            value = float(text)
        except ValueError:
            return None, f"{field.label}: {text!r} is not a number."
    if isinstance(value, float) and value != value:  # NaN parses as a float
        return None, f"{field.label}: {text!r} is not a number."
    if field.minimum is not None and value < field.minimum:
        return None, f"{field.label}: must be at least {field.minimum:g}."
    if field.maximum is not None and value > field.maximum:
        return None, f"{field.label}: must be at most {field.maximum:g}."
    return value, None


def parse_form(form, field_values, *, only=None):
    """Parse a submitted form against the catalog.

    ``form`` is a parse_qs mapping {name: [values]}. Only catalog fields
    are read — any other key is ignored, never written — and fields the
    environment overrides are skipped entirely. ``only`` restricts the
    parse to a set of field ids: the confirm POST passes the preview's
    FIELDS_FIELD list, so it re-parses exactly the state the preview
    showed (where an absent toggle or multi-select means "submitted
    empty"). Returns ``(changes, submitted, errors)``: the
    {Field: converted value} diff against the effective values, the raw
    values per field id (for re-rendering and for the preview's hidden
    inputs), and {field_id: message} conversion errors.
    """
    changes, submitted, errors = {}, {}, {}
    for field_value in field_values:
        field = field_value.field
        if field_value.overridden:
            continue
        if only is not None and field.id not in only:
            continue
        raw = form.get(field.id)
        submitted[field.id] = list(raw) if raw is not None else []
        if field.kind == "toggle":
            value = bool(raw) and any(str(v).strip().lower() in _TRUTHY for v in raw)
        elif isinstance(field_value.value, (list, tuple)):
            value = [str(v).strip() for v in raw or [] if str(v).strip()]
            # A multi-select posts its ticks in the page's order, not the
            # stored one: the same set is no change.
            if sorted(value) == sorted(str(v) for v in field_value.value):
                continue
        elif field.kind == "number":
            text = (raw[0] if raw else "").strip()
            if not text and field_value.value is None:
                # An optional number no layer sets (a model-default tool count
                # or print height) submitted empty is not a change, and not an error.
                continue
            value, error = _parse_number(field, text)
            if error:
                errors[field.id] = error
                continue
        else:
            value = (raw[0] if raw else "").strip()
            if (field.kind == "picker" and value
                    and isinstance(field_value.value, (int, float))
                    and not isinstance(field_value.value, bool)):
                try:
                    value = (int(value) if isinstance(field_value.value, int)
                             else float(value))
                except ValueError:
                    errors[field.id] = f"{field.label} must be a valid number."
                    continue
        # An optional key absent from every layer (None) submitted empty is not a change.
        if value != field_value.value and not (value == "" and field_value.value is None):
            changes[field] = value
    # Stage 5 follow rule (#1229): while timelapse.data_enabled is
    # unset its effective value only follows wrapped_enabled, and the
    # form shows that followed value. The change set above is a diff,
    # so a save writes data_enabled only when the operator changed the
    # Data toggle itself; a save that changes only Wrapped leaves the
    # key unset and the Data tab keeps following Wrapped, as
    # docs/SETTINGS.md and docs/WEBUI.md say. Never pin a followed
    # value here.
    return changes, submitted, errors


# --------------------------------------------------------------- validation

def _try_write_copy(changes, environ):
    """Validate a change set by running the real write API against a
    throwaway copy of the settings file. Returns the refusal message, or
    None when the set validates. The real file is never touched."""
    target = config_api.settings_file_path(environ)
    with tempfile.TemporaryDirectory() as tmp:
        copy = Path(tmp) / target.name
        if target.is_file():
            shutil.copyfile(target, copy)
        try:
            config_api.write_changes(
                {field.id: value for field, value in changes.items()},
                config_path=copy, environ=environ, credential_check=False)
        except config_api.WebUIConfigError as exc:
            return str(exc)
    return None


def _field_errors(changes, environ):
    """{field_id: message} for the fields that fail validation on their own,
    each with the settings loader's own message for that single change."""
    errors = {}
    for field, value in changes.items():
        message = _try_write_copy({field: value}, environ)
        if message is not None:
            errors[field.id] = message
    return errors


def validate_change_set(changes, *, environ=None):
    """(field_errors, general_error) for a parsed change set, validated
    through the real settings loader without writing anything."""
    if not changes:
        return {}, None
    message = _try_write_copy(changes, environ)
    if message is None:
        return {}, None
    field_errors = _field_errors(changes, environ)
    if field_errors:
        return field_errors, None
    return {}, message


def attribute_error(message, changes, *, environ=None):
    """Split a write refusal into (field_errors, general_error): blame the
    fields that fail on their own; anything else stays a general error
    carrying the write API's message."""
    field_errors = _field_errors(changes, environ) if changes else {}
    if field_errors:
        return field_errors, None
    return {}, message


__all__ = [
    "CONFIRMED_FIELD", "CONFIRM_FIELD", "CSRF_FIELD", "FIELDS_FIELD", "REBIND_FIELD", "REVEAL_FIELD",
    "SECTION_FIELD",
    "GROUPS",
    "LOGIN_REMEMBER_FIELD", "LOGIN_TOKEN_FIELD", "LOGIN_USER_FIELD",
    "PROVENANCE_LABELS", "attribute_error", "parse_form",
    "render_config_page", "render_login_page", "render_preview_page",
    "render_result_page", "validate_change_set",
]
