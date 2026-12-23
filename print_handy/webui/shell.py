# Shared page chrome is the frame around the controls, not their authority.
"""The one page shell for every Web UI page (#813).

Before #813 each page module assembled its own bare HTML — no
stylesheet anywhere, browser-default rendering. This module
owns the single shell they all render through now: the document head
with one inline ``<style>`` (the design tokens and component styles
ported from the console prototype catduck supplied for #813), the
header chrome (brand tile, pill navigation over the real surfaces, the
quick links to Settings and Notifications, and the dark-only theme rule).

The stylesheet is inline rather than a served file: the Web UI stays
single-process, with no external request of any kind — the font stacks
name system fonts only, exactly as they fall back in the prototype.
The one served-asset exception is the PWA foundation (#450):
PWA_HEAD_TAGS links the manifest the public PWA routes serve, and
PWA_SCRIPT registers the service worker on secure contexts only
(see :mod:`print_handy.webui.pwa`).

The interface is dark only. There is no theme toggle and no light
palette.

Every page also carries a source footer (#1158): Print Handy is
AGPL-3.0-only, and section 13 of that license expects a user
interacting over a network to be offered the corresponding source.
The footer names the running version and links the source tree at
that version's tag. It renders on bare (``chrome=False``) pages too —
the login page is the first page a network user reaches.
"""
from __future__ import annotations

import contextvars
import html

from .. import __version__

DEFAULT_THEME = "dark"

# The surfaces the header navigates to: only pages that exist, with
# Chat first (#1718: chat is the primary way to drive Print Handy).
# Pages that belong together share one header tab
# (NAV_GROUPS): making a print (a design, its sliced file, the workflow
# that prints it, and the chat that drives the same flows), the printers
# themselves, and the numbers. The group's
# own pages appear as a strip under the header while you are in it.
NAV = (
    ("/", "Status"),
    ("/designs", "Chat / Design"),
    ("/sliced", "Files"),
    ("/workflow", "Workflow"),
    ("/convert", "Convert"),
    ("/printers", "Printers"),
    ("/firmware", "Firmware"),
    ("/spools", "Spools"),
    ("/cost", "Print cost"),
)

NAV_GROUPS = {
    "/designs": ("Designs pages", ("/designs", "/chat", "/workflow", "/convert")),
    "/sliced": ("Files", ("/sliced", "/upload", "/sources", "/external-intake")),
    # A printer's own settings open from its card on the Printers page,
    # which keeps the Printers tab highlighted, so they are not in the strip.
    "/printers": ("Printer pages", ("/printers", "/firmware")),
    "/data": ("Data pages", ("/data", "/wrapped")),
}
_GROUP_OF = {child: parent for parent, (_label, children) in NAV_GROUPS.items()
             for child in children}

# The project's source repository (the same address the setup wizard
# and the model-site guides use), linked from every page's footer.
# Releases are tagged with the bare version (for example "2.2.7"), so
# the source tree for the running version is SOURCE_URL + "/tree/" +
# __version__.
SOURCE_URL = "https://github.com/catduckgnaf/print-handy"

CSS = """
:root {
  --color-bg: #12110f;
  --color-surface: #1c1a17;
  --color-surface-raised: #24211d;
  --color-ink: #f3efe6;
  --color-muted: #a89b8c;
  --color-line: #34302b;
  --color-border-strong: #4a443d;
  --color-accent: #e07a3d;
  --color-accent-ink: #1a100c;
  --color-focus: #f2a265;
  --focus-ring: 0 0 0 2px var(--color-bg), 0 0 0 4px var(--color-focus);
  --color-ok: #8dcea8;
  --color-ok-bg: #1a3326;
  --color-warn: #e4c07a;
  --color-warn-bg: #3a2e14;
  --color-bad: #f0a8a2;
  --color-bad-bg: #3a1c1c;
  --font-sans: "IBM Plex Sans", ui-sans-serif, system-ui, sans-serif;
  --font-mono: "IBM Plex Mono", ui-monospace, monospace;
  --space-1: 0.25rem;
  --space-2: 0.5rem;
  --space-3: 0.75rem;
  --space-4: 1rem;
  --space-5: 1.5rem;
  --space-6: 2rem;
  --text-xs: 0.75rem;
  --text-sm: 0.875rem;
  --text-base: 1rem;
  --text-lg: 1.125rem;
  --text-xl: 1.375rem;
  --radius-sm: 0.375rem;
  --radius-card: 0.75rem;
  --radius-pill: 999px;
  --content-max: 56rem;
  --content-wide: 72rem;
  color-scheme: dark;
}
* { box-sizing: border-box; }
/* Reserve the scrollbar's width on every page, so moving between a short
   page and a long one never shifts the layout sideways. */
html { scrollbar-gutter: stable; }
body {
  margin: 0;
  background: var(--color-bg);
  color: var(--color-ink);
  font-family: var(--font-sans);
  line-height: 1.45;
}
a { color: var(--color-accent); }
:focus-visible { outline: none; box-shadow: var(--focus-ring); }
code, .mono { font-family: var(--font-mono); font-size: 0.92em; }
.wrap { max-width: 56rem; margin: 0 auto; padding: 0 var(--space-4); }
.two-col { display: grid; grid-template-columns: minmax(0, 1fr); gap: var(--space-4); }
header.site {
  background: var(--color-surface);
  border-bottom: 1px solid var(--color-line);
}
header.site .wrap {
  position: relative;
  display: flex; flex-wrap: wrap; align-items: center;
  justify-content: space-between; gap: 0.75rem;
  padding-top: 0.75rem; padding-bottom: 0.75rem;
}
.brand { display: flex; align-items: center; gap: 0.75rem; }
.brand .tile {
  display: grid; place-items: center; width: 2.25rem; height: 2.25rem;
  border-radius: var(--radius-card); background: var(--color-accent);
  color: var(--color-accent-ink); font-weight: 600; font-size: 0.875rem;
}
.brand .name { font-weight: 600; font-size: 0.875rem; line-height: 1.2; }
.brand .sub { font-family: var(--font-mono); font-size: 0.75rem; color: var(--color-muted); }
.chrome-right { display: flex; flex-wrap: wrap; align-items: center; gap: 0.5rem; flex-basis: 100%; min-width: 0; }
nav.pills { display: flex; flex-wrap: wrap; gap: 0.25rem; }
nav.pills a {
  padding: 0.5rem 0.75rem; border-radius: var(--radius-card);
  color: var(--color-ink); text-decoration: none; font-size: 0.875rem; font-weight: 500;
}
nav.pills a:hover { background: var(--color-line); color: var(--color-ink); }
nav.pills a.active, .config-tabs a[aria-current="page"] { background: var(--color-ink); color: var(--color-bg); }
.subnav-bar { border-bottom: 1px solid var(--color-line); background: var(--color-surface); }
nav.subnav { display: flex; flex-wrap: wrap; gap: 0.25rem; }
nav.subnav a {
  padding: 0.625rem 0.75rem; border-bottom: 2px solid transparent;
  color: var(--color-muted); text-decoration: none; font-size: 0.875rem; font-weight: 500;
}
nav.subnav a:hover { color: var(--color-ink); }
nav.subnav a.active { color: var(--color-ink); border-bottom-color: var(--color-accent); }
.header-quicklinks { display: flex; flex-wrap: wrap; gap: 0.375rem; margin-left: auto; }
.header-quicklinks a { padding: 0.375rem 0.625rem; border-radius: var(--radius-card); color: var(--color-ink); text-decoration: none; font-size: 0.875rem; }
.header-quicklinks a:hover, .header-quicklinks a.active { background: var(--color-line); }
main .wrap { padding-top: 1rem; padding-bottom: 2rem; }
h1 { font-size: 1.5rem; font-weight: 600; letter-spacing: -0.01em; margin: 0 0 0.75rem; }
h2 { font-size: 1.125rem; font-weight: 600; margin: 1.25rem 0 0.5rem; }
h3 { font-size: 1rem; font-weight: 600; margin: 1rem 0 0.5rem; }
p { margin: 0.5rem 0; }
.eyebrow {
  font-size: 0.75rem; font-weight: 500; text-transform: uppercase;
  letter-spacing: 0.08em; color: var(--color-muted); margin: 0 0 0.25rem;
}
.muted { color: var(--color-muted); }
.site-footer { font-size: 0.85rem; color: var(--color-muted); padding: 0 0 2rem; }
.card {
  background: var(--color-surface); border: 1px solid var(--color-line);
  border-radius: var(--radius-card); padding: 1rem; margin: 1rem 0;
}
.card > :first-child { margin-top: 0; }
.card > :last-child { margin-bottom: 0; }
table {
  width: 100%; border-collapse: separate; border-spacing: 0;
  border: 1px solid var(--color-line); border-radius: var(--radius-card);
  overflow: hidden; margin: 1rem 0; font-size: 0.9375rem;
}
th, td {
  padding: 0.5rem 0.75rem; text-align: left; vertical-align: top;
  border-bottom: 1px solid var(--color-line);
}
tr:last-child > th, tr:last-child > td { border-bottom: none; }
th { color: var(--color-muted); font-weight: 500; }
.wrap-anywhere { overflow-wrap: anywhere; }
.table-wrap { margin: 1rem 0; }
.table-scroll { overflow-x: auto; margin: 1rem 0; }
.table-wrap > table, .table-scroll > table { margin: 0; }
.table-hidden-cue { display: none; }
.table-hidden-list {
  margin: var(--space-2) 0 0; padding-left: var(--space-4);
  color: var(--color-muted); font-size: var(--text-sm);
}
form label { display: block; margin: 0 0 0.75rem; font-weight: 500; }
form label > input:not([type=checkbox]), form label > select { margin-top: 0.375rem; }
table.rows th { width: 12rem; }
form.inline { display: flex; flex-wrap: wrap; align-items: center; gap: 0.5rem; margin: 0.25rem 0; }
form.inline label { display: inline-flex; align-items: center; gap: 0.375rem; margin: 0; }
form.inline label > input:not([type=checkbox]), form.inline label > select { width: auto; margin-top: 0; }
form.inline input[type=number] { max-width: 7rem; }
.field { margin: 0 0 0.75rem; }
.field > label, .field .flabel { display: block; font-weight: 500; margin-bottom: 0.375rem; }
.badge {
  display: inline-block; padding: 0.1rem 0.5rem; margin-left: 0.375rem;
  border: 1px solid var(--color-line); border-radius: 999px;
  font-size: 0.75rem; font-weight: 400; color: var(--color-muted);
  vertical-align: middle; white-space: nowrap;
}
.badge.ok { background: var(--color-ok-bg); color: var(--color-ok); border-color: transparent; }
.badge.warn { background: var(--color-warn-bg); color: var(--color-warn); border-color: transparent; }
.badge.bad { background: var(--color-bad-bg); color: var(--color-bad); border-color: transparent; }
input, select, textarea {
  width: 100%; padding: 0.5rem 0.75rem; font: inherit;
  background: var(--color-bg); color: var(--color-ink);
  border: 1px solid var(--color-line); border-radius: var(--radius-card);
}
input[type="checkbox"] { width: 1.25rem; height: 1.25rem; min-height: 1.25rem; accent-color: var(--color-accent); vertical-align: middle; }
input[type="radio"] { width: 1.25rem; height: 1.25rem; accent-color: var(--color-accent); vertical-align: middle; }
input:disabled, select:disabled, textarea:disabled { opacity: 0.55; }
button, .button {
  display: inline-block; padding: 0.5rem 1rem; font: inherit; font-weight: 500;
  background: var(--color-ink); color: var(--color-bg);
  border: 1px solid transparent; border-radius: var(--radius-card);
  cursor: pointer; text-decoration: none;
}
button.secondary, .button.secondary {
  background: var(--color-surface); color: var(--color-ink); border-color: var(--color-line);
}
button.accent, .button.accent { background: var(--color-accent); color: var(--color-accent-ink); }
button.danger, .button.danger {
  background: var(--color-bad-bg); color: var(--color-bad); border-color: var(--color-bad);
}
.control { box-sizing: border-box; }
details.disclosure {
  border: 1px solid var(--color-line); border-radius: var(--radius-card);
  padding: var(--space-3) var(--space-4); margin: var(--space-3) 0;
  background: var(--color-surface);
}
details.disclosure > summary {
  cursor: pointer; font-weight: 600; list-style-position: inside;
}
details.disclosure[open] > summary { margin-bottom: var(--space-3); }
button:disabled { opacity: 0.55; cursor: default; }
.error { color: var(--color-bad); }
.chat-log { list-style: none; margin: 1rem 0; padding: 0; display: grid; gap: 0.75rem; }
.chat-msg { max-width: 46rem; border: 1px solid var(--color-line); border-radius: var(--radius-card);
  padding: 0.625rem 0.875rem; background: var(--color-surface); }
.chat-msg.chat-op { justify-self: end; background: var(--color-bg); border-color: var(--color-accent); }
.chat-who { display: block; font-size: 0.75rem; font-weight: 600; color: var(--color-muted); margin-bottom: 0.25rem; }
.chat-body > :first-child { margin-top: 0; }
.chat-body > :last-child { margin-bottom: 0; }
.chat-body ul, .chat-body ol { padding-left: 1.25rem; margin: 0.5rem 0; }
.chat-body img { max-width: 100%; height: auto; border-radius: 0.5rem; }
.chat-body figure { margin: 0; }
.chat-note { color: var(--color-muted); font-size: 0.875rem; text-align: center; }
.chat-working .chat-body { color: var(--color-muted); font-style: italic; }
.chat-prompt { border: 1px solid var(--color-accent); border-radius: var(--radius-card);
  padding: 0.75rem 1rem; margin: 1rem 0; background: var(--color-surface); }
.chat-choices { display: flex; flex-wrap: wrap; gap: 0.5rem; margin-top: 0.5rem; }
.chat-choices form.inline { display: inline; margin: 0; }
.chat-body figcaption { font-size: 0.75rem; color: var(--color-muted); margin-top: 0.25rem; }
.design-head { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between;
  gap: 0.5rem; margin: -0.25rem 0 0.5rem; }
.design-head p { margin: 0; }
.design-composer { margin-bottom: 2rem; }
.design-catalog { min-width: 40rem; }
.save-state { display: inline-block; margin-left: 0.5rem; font-size: 0.875rem; color: var(--color-muted); }
.save-state[data-kind="ok"] { color: var(--color-ok); }
.save-state[data-kind="error"] { color: var(--color-bad); }
.help, .note { color: var(--color-muted); font-size: 0.875rem; }
.field > .help { margin: 0.25rem 0 0; }
form.printer-add .bambu-only { display: none; }
form.printer-add:has(option[data-connection="bambulab_lan"]:checked) .bambu-only { display: block; }
.notice, .banner {
  background: var(--color-surface); border: 1px solid var(--color-line);
  border-radius: var(--radius-card); padding: 0.75rem 1rem; margin: 1rem 0;
}
.banner { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 0.75rem; }
.toasts { max-width: 56rem; margin: 0 auto; padding: 1rem 1rem 0; display: grid; gap: 0.5rem; }
.toast {
  display: flex; flex-wrap: wrap; align-items: center; gap: 0.75rem;
  background: var(--color-surface); border: 1px solid var(--color-accent);
  border-radius: var(--radius-card); padding: 0.75rem 1rem;
}
.toast-body { flex: 1 1 16rem; }
.toast-dismiss { margin: 0; }
.toast-dismiss button.link { background: none; border: 0; padding: 0; color: var(--color-muted); text-decoration: underline; cursor: pointer; font: inherit; }
.overall-head { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 0.75rem; }
.overall-head h2 { margin: 0; font-size: 1.375rem; }
.progress {
  height: 0.5rem; border-radius: 999px; background: var(--color-line);
  overflow: hidden; margin: 0.75rem 0 0.25rem;
}
.progress > i { display: block; height: 100%; background: var(--color-accent); }
.job-line { font-weight: 500; margin: 0.75rem 0 0; overflow-wrap: anywhere; }
.dash-health { display: grid; grid-template-columns: repeat(auto-fit, minmax(9rem, 1fr)); gap: 0.75rem; margin: 1rem 0; }
.dash-health .stat { background: var(--color-surface); border: 1px solid var(--color-line); border-radius: var(--radius-card); padding: 0.75rem 1rem; }
.dash-health .stat .v { font-size: 1.25rem; font-weight: 600; }
.dash-top { display: flex; flex-wrap: wrap; gap: 1rem; }
.chat-composer { position: sticky; bottom: 0; z-index: 2; background: var(--color-bg); padding-top: 0.5rem; }
nav.config-tabs { flex-wrap: nowrap; overflow-x: auto; }
/* Settings sections: one picker row on a narrow screen, a list beside the
   form from 64rem up. Exactly one of the two is shown. */
.config-side .config-tabs { display: none; }
.section-picker { display: flex; align-items: center; gap: 0.5rem; margin: 0 0 0.75rem; }
.section-picker label { margin: 0; }
.section-picker select { flex: 1; min-width: 0; }
.config-main { min-width: 0; }
.staged-bar {
  position: sticky; bottom: 0; z-index: 3;
  display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 0.5rem 0.75rem;
  background: var(--color-surface-raised); border: 1px solid var(--color-border-strong);
  border-radius: var(--radius-card); padding: 0.75rem 1rem;
}
.staged-bar[hidden], .staged-actions[hidden] { display: none; }
.staged-count { margin: 0; font-weight: 500; }
.staged-count[data-kind="error"] { color: var(--color-bad); }
.staged-actions { display: flex; flex-wrap: wrap; gap: 0.5rem; }
.staged-review { flex-basis: 100%; max-height: 40vh; overflow-y: auto; margin: 0; padding-left: 1.25rem; overflow-wrap: anywhere; }
.staged-review p { margin: 0.25rem 0; }
.restock-cards { display: grid; gap: 0.75rem; }
.dash-cam { flex: 2 1 20rem; min-width: 0; }
.dash-cam img { width: 100%; display: block; border-radius: var(--radius-card); }
.dash-screen img { width: 100%; display: block; border-radius: var(--radius-card); }
.printer-layout { display: flex; flex-wrap: wrap; gap: 1rem; }
.printer-settings-col { flex: 1 1 15rem; min-width: 0; }
.printer-screen-col { flex: 2 1 20rem; min-width: 0; }
.printer-screen-col img { width: 100%; display: block; border-radius: var(--radius-card); }
.dash-side { flex: 1 1 15rem; min-width: 0; }
.ring-wrap { position: relative; width: 8.5rem; height: 8.5rem; }
.ring-center { position: absolute; inset: 0; display: grid; place-content: center; text-align: center; }
.ring-center .pct { font-size: 1.6rem; font-weight: 600; line-height: 1.1; }
.temps { display: flex; flex-wrap: wrap; gap: 0.75rem; margin-top: 0.75rem; }
.temp-box { border: 1px solid var(--color-line); border-radius: var(--radius-card); padding: 0.5rem 0.75rem; min-width: 7rem; }
.temp-box .v { font-size: 1.375rem; font-weight: 600; }
.temp-chart { width: 100%; height: 6rem; display: block; }
.temp-chart polyline { fill: none; stroke-width: 2; vector-effect: non-scaling-stroke; }
.temp-chart .nozzle { stroke: var(--color-accent); }
.temp-chart .bed { stroke: var(--color-warn); }
.temp-chart .target { stroke-dasharray: 6 4; stroke-width: 1.5; opacity: 0.8; }
.temp-row { display: flex; align-items: center; gap: 0.75rem; margin: 0.25rem 0; }
.temp-name { width: 4.5rem; flex: none; font-size: 0.9rem; }
.temp-row .temp-plot { flex: 1; min-width: 0; }
.temp-row .temp-chart { height: 3.5rem; }
.temp-plot { position: relative; padding-left: 3rem; }
.temp-axis { position: absolute; left: 0; font-size: 0.75rem; color: var(--color-muted); }
.temp-axis.top { top: 0; }
.temp-axis.bottom { bottom: 0; }
.key { display: inline-block; width: 0.9rem; height: 0.2rem; margin-right: 0.3rem; vertical-align: middle; }
.key.nozzle { background: var(--color-accent); }
.key.bed { background: var(--color-warn); }
.dash-panel { border-top: 1px solid var(--color-line); margin-top: 1rem; padding-top: 0.75rem; }
.dash-panel h3, .hw-panel h3 { margin: 0 0 0.5rem; font-size: 1rem; }
.dash-job { display: flex; align-items: center; gap: 1rem; flex-wrap: wrap; }
.dash-controls { margin-top: 0.75rem; }
.dash-card .job-line { overflow-wrap: anywhere; }
.disc { box-shadow: inset 0 0 0 1px rgba(255, 255, 255, 0.25); }
.slot .slot-action { white-space: nowrap; }
.panel-action { margin: 0.5rem 0 0.15rem; }
.hw-more summary, .sys-details summary { cursor: pointer; font-weight: 600; }
.hw-more { margin-top: 0.5rem; }
.sys-details { margin-top: 1rem; }
.sys-details[open] summary { margin-bottom: 0.75rem; }
.hw-panels { display: flex; flex-wrap: wrap; gap: 1rem; margin: 0.75rem 0; }
.hw-panel { flex: 1 1 15rem; min-width: 0; border: 1px solid var(--color-line); border-radius: var(--radius-card); padding: 0.5rem 0.75rem; }
.hw-defaults { width: 100%; border-collapse: collapse; font-size: 0.9rem; }
.hw-defaults th, .hw-defaults td { text-align: left; padding: 0.15rem 0.4rem; }
button.danger, .button.danger { background: var(--color-bad-bg); color: var(--color-bad); }
button.danger[data-estop] { font-weight: 700; padding: 0.6rem 1.1rem; background: #c62828; color: #fff; border: 0; }
button.danger[data-estop]:hover, button.danger[data-estop]:focus-visible { background: #b71c1c; outline: 3px solid #ef9a9a; outline-offset: 2px; }
.slots { display: flex; flex-wrap: wrap; align-items: stretch; gap: 1rem; margin: 0.75rem 0; }
.slot { width: 6.5rem; text-align: center; }
.slot-link { display: flex; flex-direction: column; align-items: center; color: inherit; text-decoration: none; border: 1px solid transparent; border-radius: 0.5rem; padding: 0.4rem; transition: background-color 120ms ease, border-color 120ms ease, box-shadow 120ms ease; }
.slot-link:hover { background: var(--color-panel); border-color: var(--color-line); }
.slot-link:focus-visible { outline: 3px solid var(--color-accent); outline-offset: 2px; }
.slot-action { display: inline-block; margin-top: auto; padding: 0.25rem 0.5rem; border: 1px solid var(--color-line); border-radius: 0.35rem; font-size: 0.8rem; font-weight: 600; }
.slot .disc { margin-bottom: 0.375rem; }
.disc { display: inline-block; width: 2.6rem; height: 2.6rem; border-radius: 50%; border: 2px solid var(--color-line); background: var(--color-bg); }
.disc.small { width: 1.4rem; height: 1.4rem; vertical-align: middle; }
.disc.square { border-radius: 2px; box-shadow: 0 0 0 1px var(--color-text); }
.disc.empty { border-style: dashed; }
.shelf-row { display: flex; align-items: center; gap: 0.5rem; margin: 0.25rem 0; }
.status-grid { display: grid; grid-template-columns: minmax(0, 1fr); }
.phone-fold > summary { cursor: pointer; }
.phone-fold > summary > h2 { display: inline; }
.firmware-report { white-space: pre-wrap; overflow-wrap: break-word; }
.readiness-command { overflow-wrap: anywhere; }
.recent-row { display: flex; justify-content: space-between; gap: 0.5rem 1rem; padding: 0.5rem 0; border-bottom: 1px solid var(--color-line); }
.recent-row > :first-child { min-width: 0; }
.recent-row > .muted:last-child { flex: none; }
.recent-row:last-child { border-bottom: none; }
ol.steps { display: flex; flex-wrap: wrap; gap: 0.5rem; list-style: none; margin: 1rem 0; padding: 0; font-size: 0.875rem; }
ol.steps li { padding: 0.3rem 0.75rem; border-radius: var(--radius-card); background: var(--color-surface); color: var(--color-muted); border: 1px solid var(--color-line); }
ol.steps li.done { background: var(--color-ok-bg); color: var(--color-ok); border-color: transparent; }
ol.steps li.current { background: var(--color-ink); color: var(--color-bg); border-color: transparent; font-weight: 500; }
.step-actions { display: flex; flex-wrap: wrap; gap: 0.5rem; margin-top: 1rem; }
.step-actions .spacer { flex: 1; }
pre {
  overflow-x: auto; background: var(--color-surface);
  border: 1px solid var(--color-line); border-radius: var(--radius-card); padding: 1rem;
}
img { max-width: 100%; }
/* A swatch beside a filament color name or code. */
.swatch-label { display: inline-flex; align-items: center; gap: 0.4rem; }
.swatch-label > .disc { flex: none; }
@media (max-width: 40rem) {
  table.rows th { width: auto; }
  th, td { padding: 0.45rem 0.5rem; }
  /* In a scroll box a phone scrolls the table sideways instead of
     squeezing every column into a strip of single letters. */
  .table-scroll th { white-space: nowrap; }
  .table-scroll td { min-width: 7rem; }
  /* Keep wide tables readable instead of squeezing words into columns. */
  .table-scroll { max-width: 100%; overflow-x: auto; -webkit-overflow-scrolling: touch; }
  .table-hidden-cue {
    display: block; margin: 0 0 var(--space-3); padding: var(--space-2) var(--space-3);
    background: var(--color-surface); border: 1px solid var(--color-line);
    border-radius: var(--radius-card);
  }
  .table-hidden-cue > summary {
    display: flex; align-items: center; cursor: pointer;
    font-size: var(--text-sm); font-weight: 500; color: var(--color-accent);
  }
  .table-wrap table.data-table {
    border: 0; border-radius: 0; background: transparent;
    min-width: 0; overflow: visible;
  }
  .table-wrap table.data-table thead { display: none; }
  .table-wrap table.data-table,
  .table-wrap table.data-table tbody,
  .table-wrap table.data-table tr,
  .table-wrap table.data-table td { display: block; width: 100%; }
  .table-wrap table.data-table tr {
    background: var(--color-surface); border: 1px solid var(--color-line);
    border-radius: var(--radius-card); padding: var(--space-3); margin-bottom: var(--space-3);
  }
  .table-wrap table.data-table tr:last-child { margin-bottom: 0; }
  .table-wrap table.data-table td {
    display: grid; grid-template-columns: minmax(0, 1fr); gap: var(--space-1);
    padding: var(--space-2) 0; min-width: 0; white-space: normal;
    border-bottom: 1px solid var(--color-line); overflow-wrap: break-word;
  }
  .table-wrap table.data-table td.wrap-anywhere { overflow-wrap: anywhere; }
  .table-wrap table.data-table td a,
  .table-wrap table.rows td a {
    display: inline-flex; align-items: center;
    min-height: 2.75rem; min-width: 2.75rem; width: fit-content; box-sizing: border-box;
  }
  .table-wrap table.data-table td:last-child { border-bottom: none; padding-bottom: 0; }
  .table-wrap table.data-table td:first-child { padding-top: 0; }
  .table-wrap table.data-table td::before {
    content: attr(data-label); font-size: var(--text-xs); font-weight: 600;
    color: var(--color-muted); text-transform: uppercase; letter-spacing: 0.04em;
  }
  .table-wrap table.data-table td[data-label=""]::before { display: none; }
  .table-wrap table.data-table td.col-mobile-hidden,
  .table-wrap table.data-table th.col-mobile-hidden { display: none; }
  .table-wrap table.data-table td form.inline { display: flex; flex-wrap: wrap; gap: var(--space-2); }
  .table-wrap table.data-table td form.inline label { white-space: normal; }
  .table-wrap table.data-table td form.inline select { max-width: 100%; }
  .table-wrap table.rows,
  .table-wrap table.rows tbody,
  .table-wrap table.rows tr,
  .table-wrap table.rows th,
  .table-wrap table.rows td { display: block; width: 100%; }
  .table-wrap table.rows tr {
    padding: var(--space-2) var(--space-3); border-bottom: 1px solid var(--color-line);
  }
  .table-wrap table.rows tr:last-child { border-bottom: none; }
  .table-wrap table.rows th {
    width: auto; padding: 0 0 var(--space-1); border-bottom: none;
    font-size: var(--text-xs); text-transform: uppercase; letter-spacing: 0.04em;
  }
  .table-wrap table.rows td {
    padding: 0; border-bottom: none; min-width: 0; overflow-wrap: break-word;
  }
  .table-wrap table.rows td.wrap-anywhere { overflow-wrap: anywhere; }
  input:not([type="checkbox"]):not([type="radio"]):not([type="range"]):not([type="file"]),
  select, textarea, button { max-width: 100%; min-height: 2.75rem; box-sizing: border-box; }
  input[type="checkbox"], input[type="radio"] { min-height: 1.25rem; }
  a.button, nav.pills a, nav.subnav a, .header-quicklinks a,
  .slot-action, .config-tabs a {
    display: inline-flex;
    align-items: center;
    min-height: 2.75rem;
    box-sizing: border-box;
  }
  .slot-link, summary { min-height: 2.75rem; box-sizing: border-box; }
  details.disclosure > summary { min-height: 2.75rem; display: flex; align-items: center; }
  .printer-layout { display: grid; grid-template-columns: minmax(0, 1fr); }
  .printer-settings-col p { display: flex; flex-wrap: wrap; align-items: center; gap: 0.4rem; }
  .printer-settings-col p .button { display: inline-flex; margin: 0; }
  .printer-card h3 { overflow-wrap: anywhere; }
  .firmware-table-scroll th, .firmware-table-scroll td { white-space: nowrap; }
  .firmware-intro { padding-left: 1.1rem; }
  .firmware-help dd { margin: 0 0 0.5rem 0; }
  .firmware-help code { overflow-wrap: anywhere; }
  .slot-link { min-height: 10rem; }
  .slot-link .slot-action { white-space: normal; }
  /* Status on a phone (#1765): each filament slot is one row with room for
     a long name, and the row itself is the link. */
  .status-grid .card { margin: var(--space-2) 0; padding: var(--space-3) var(--space-4); }
  .status-grid .dash-health:has(> [data-ok]) { display: none; }
  /* The printer's own card, right below, shows the same job. */
  .status-head .card > .job-line, .status-head .card > .progress,
  .status-head .card > .progress ~ p { display: none; }
  .status-grid .dash-job { flex-wrap: nowrap; }
  .status-grid .dash-job > :last-child { min-width: 0; font-size: var(--text-sm); }
  .status-grid .dash-job p { margin: var(--space-1) 0 0; }
  .status-grid .dash-panel { margin-top: var(--space-2); padding-top: var(--space-2); }
  .status-grid .dash-panel h3 { margin-bottom: 0; }
  .status-grid .card.phone-fold, .status-grid .dash-card > .disclosure { padding-top: 0; padding-bottom: 0; }
  .status-grid .card.phone-fold[open], .status-grid .dash-card > .disclosure[open] { padding-bottom: var(--space-3); }
  .status-grid .slots { flex-direction: column; gap: 0; margin: var(--space-1) 0; }
  .status-grid .slot {
    display: grid; grid-template-columns: auto auto minmax(0, 1fr) auto;
    column-gap: var(--space-2); align-items: center; width: 100%;
    min-height: 2.75rem; padding: 0.125rem 0; text-align: left; font-size: var(--text-sm);
  }
  .status-grid .slot > .muted, .status-grid .temp-box > .muted { font-size: var(--text-xs); }
  .status-grid .slot > .disc { grid-row: 1 / 3; width: 1.75rem; height: 1.75rem; margin: 0; }
  .status-grid .slot > :nth-child(2) { grid-column: 2 / 4; }
  .status-grid .slot > :nth-child(3) { grid-column: 2; }
  .status-grid .slot > .slot-action { display: none; }
  .status-grid .slot-link::after { content: "→"; grid-area: 1 / 4 / 3 / 5; color: var(--color-accent); }
  .status-grid .ring-wrap { flex: none; width: 6rem; height: 6rem; }
  .status-grid .ring-center { font-size: var(--text-xs); }
  .status-grid .ring-center .pct { font-size: 1.25rem; }
  .status-grid .temps { gap: var(--space-2); margin-top: var(--space-2); }
  .status-grid .temp-box { padding: var(--space-1) var(--space-3); }
  .status-grid .temp-box .v { font-size: var(--text-lg); }
  .phone-fold > summary { display: flex; align-items: center; }
  .phone-fold > summary::before { content: "▸"; margin-right: var(--space-2); }
  .phone-fold[open] > summary::before { content: "▾"; }
  nav.pills { width: 100%; }
  header.site nav.pills { flex-wrap: nowrap; overflow-x: auto; -webkit-overflow-scrolling: touch; scrollbar-width: thin; }
  header.site nav.pills a { flex: 0 0 auto; white-space: nowrap; }
  .table-scroll form.inline label { white-space: nowrap; }
  .table-scroll form.inline select { max-width: 13rem; }
  /* File picker buttons are controls too; align their box with other mobile inputs. */
  input[type="file"] { min-height: 2.75rem; box-sizing: border-box; }
  /* Enlarge the actual remembered-session label target, not only its checkbox. */
  form[action="/login"] p:has(> input[type="checkbox"][name="remember"]) { display: flex; align-items: center; gap: 0.5rem; }
  form[action="/login"] p:has(> input[type="checkbox"][name="remember"]) label { display: inline-flex; align-items: center; min-height: 2.75rem; }
  /* A checkbox or radio stays visually compact; its label is the 44px tap
     target, whether it wraps the box or names it with for= beside it. */
  label:has(> input[type="checkbox"]), label:has(> input[type="radio"]),
  p:has(> input[type="checkbox"]) > label[for], p:has(> input[type="radio"]) > label[for],
  .field:has(> input[type="checkbox"]) > label[for] {
    display: inline-flex; align-items: center; gap: 0.5rem;
    min-height: 2.75rem; min-width: 2.75rem; box-sizing: border-box;
  }
  /* The tap target already leaves room below the label, so the help stays by its own box. */
  .field:has(> input[type="checkbox"]) > label[for] { margin-bottom: 0; }
  .spools-page > nav[aria-label="Printer"] a { display: inline-flex; align-items: center; min-height: 2.75rem; box-sizing: border-box; }
  /* Keep the brand and quick destinations readable above full-width tabs. */
  header.site .wrap { gap: 0.5rem; }
  .header-quicklinks { margin-left: auto; }
  .header-quicklinks a { padding: 0.375rem 0.5rem; }
  .chrome-right { flex-basis: 100%; }
  nav.pills a { padding: 0.4rem 0.6rem; }
  nav.subnav a { padding: 0.5rem 0.6rem; }
  .cost-submit {
    position: sticky; bottom: 0; z-index: 3;
    margin: 0 -0.25rem; padding: 0.75rem 0.25rem;
    background: var(--color-bg);
  }
}
@media (min-width: 40.001rem) and (max-width: 63.999rem) {
  .wrap { padding: 0 var(--space-5); }
  /* Seven columns on a tablet: the name column keeps room for a whole word. */
  .design-catalog { font-size: var(--text-sm); }
  .design-catalog th, .design-catalog td { padding: var(--space-2); }
  .design-catalog td.wrap-anywhere { min-width: 14rem; }
}
@media (min-width: 64rem) {
  .wrap.wide { max-width: var(--content-wide); }
  .two-col { grid-template-columns: minmax(0, 1.4fr) minmax(0, 1fr); align-items: start; }
  .dash-top { display: grid; grid-template-columns: minmax(0, 1.2fr) minmax(0, 0.8fr); align-items: start; }
  .status-grid {
    grid-template: "cards head" auto "cards side" 1fr / minmax(0, 1.4fr) minmax(0, 1fr);
    column-gap: var(--space-4);
  }
  .status-head { grid-area: head; }
  .status-cards { grid-area: cards; }
  .status-side { grid-area: side; }
  .status-grid .dash-top { grid-template-columns: minmax(0, 1fr); }
  .config-layout { display: grid; grid-template-columns: 14rem minmax(0, 1fr); align-items: start; gap: 1.5rem; }
  .config-side .section-picker { display: none; }
  .config-side nav.config-tabs { display: flex; flex-direction: column; overflow-x: visible; }
  .restock-cards { grid-template-columns: repeat(2, minmax(0, 1fr)); }
}
/* Pasta Wrapped: the Wrapped page is a scrolling story of
   full-screen sections. Every rule is scoped to .wrapped (or, for
   the scroll behavior, to a document containing one, via :has), so
   no other page's layout or scrolling changes. */
html:has(.wrapped) { scroll-behavior: smooth; }
@media (min-height: 30rem) {
  html:has(.wrapped) { scroll-snap-type: y proximity; }
}
@media (prefers-reduced-motion: reduce) {
  html:has(.wrapped) { scroll-behavior: auto; scroll-snap-type: none; }
}
.wrapped-screen {
  min-height: 100vh; min-height: 100svh;
  display: flex; flex-direction: column; justify-content: center;
  padding: 2rem 0; scroll-snap-align: start;
}
.wrapped > section:nth-of-type(even) {
  background: var(--color-surface); border: 1px solid var(--color-line);
  border-radius: var(--radius-card); padding-left: 1.5rem; padding-right: 1.5rem;
}
.wrapped-screen > h2 { font-size: 1.5rem; margin-top: 0; }
.wrapped-screen > .eyebrow { color: var(--color-accent); }
.wrapped-big {
  font-size: clamp(3rem, 16vw, 8.5rem); font-weight: 700;
  line-height: 1.02; letter-spacing: -0.02em; margin: 0.5rem 0;
  overflow-wrap: anywhere;
}
.wrapped-big-text { font-size: clamp(2rem, 9vw, 4.5rem); }
.wrapped-caption { font-size: 1.125rem; color: var(--color-muted); margin: 0.25rem 0 0; }
.wrapped-lede { font-size: 1.25rem; }
.wrapped-hero h1 { font-size: clamp(2.25rem, 8vw, 4rem); }
.wrapped-cue { color: var(--color-muted); font-size: 1.5rem; margin-top: 2rem; }
.wrapped figure { margin: 1rem 0; }
.wrapped svg { max-width: 100%; height: auto; }
.wrapped video { width: 100%; height: auto; border-radius: var(--radius-card); background: #000; }
.wrapped-sharecard { text-align: center; align-items: center; }
.wrapped-finale { padding-top: 1rem; }
""".strip()


# The one script in the shell (#840): on any form submit, honor the
# form's (or the clicked button's, or a selected option's) data-confirm
# with a confirm dialog,
# then disable the form's submit buttons so a slow action cannot be
# sent twice, labeling the clicked one from its data-busy. Forms whose
# clicked button carries the value (debug on/off, the walkthrough's
# steps) get a hidden mirror of that button first: a disabled button
# drops out of the submitted data, so without the mirror the value
# would be lost. Without JavaScript every page behaves exactly as
# before — this is pending-state polish only, never a gate.
#
# A page restored from the browser's back/forward cache keeps that
# pending state, so a pageshow handler for the persisted (bfcache)
# case undoes it: buttons this script disabled (marked
# data-ph-disabled) are re-enabled, the clicked button's original
# label (saved in data-ph-label before the busy label replaced it)
# is restored, and the injected submitter mirrors (marked
# data-ph-mirror) are removed so a stale action value cannot be
# submitted again on a later submit.
SUBMIT_SCRIPT = (
    "<script>document.addEventListener('submit',function(e){var f=e.target;"
    "var o=f.querySelector('option[data-confirm]:checked');"
    "var ask=f.dataset.confirm||(e.submitter&&e.submitter.dataset?"
    "e.submitter.dataset.confirm:null)||(o?o.dataset.confirm:null);"
    "if(ask&&!confirm(ask)){e.preventDefault();return;}"
    "if(e.submitter&&e.submitter.name){var h=document.createElement('input');"
    "h.type='hidden';h.name=e.submitter.name;h.value=e.submitter.value;"
    "h.setAttribute('data-ph-mirror','');f.appendChild(h);}"
    "f.querySelectorAll('button[type=submit]').forEach(function(b){"
    "b.setAttribute('data-ph-disabled','');b.disabled=true;"
    "if(b===e.submitter){if(b.dataset.phLabel===undefined)"
    "b.dataset.phLabel=b.textContent;"
    "b.textContent=b.dataset.busy||'Working…';}});});"
    "window.addEventListener('pageshow',function(e){if(!e.persisted)return;"
    "document.querySelectorAll('button[type=submit][data-ph-disabled]')"
    ".forEach(function(b){b.disabled=false;b.removeAttribute('data-ph-disabled');"
    "if(b.dataset.phLabel!==undefined){b.textContent=b.dataset.phLabel;"
    "b.removeAttribute('data-ph-label');}});"
    "document.querySelectorAll('input[data-ph-mirror]')"
    ".forEach(function(h){h.remove();});});"
    "</script>")

# The favicon and touch icon links, in every page head (#1456). The
# files are the branding icons in webui/static (byte copies of
# assets/branding, pinned equal by tests/test_webui_favicon.py), served
# by the public /favicon.ico and /static/* routes in routes.py, so the
# browser can fetch them before or without a login, the login page
# included.
ICON_HEAD_TAGS = (
    '<link rel="icon" type="image/x-icon" href="/favicon.ico">'
    '<link rel="icon" type="image/png" sizes="32x32" href="/static/icon-32.png">'
    '<link rel="icon" type="image/png" sizes="16x16" href="/static/icon-16.png">'
    '<link rel="apple-touch-icon" sizes="180x180" href="/static/icon-180.png">'
)

# PWA head tags (#450 Phase 1): the manifest link, the theme colors
# (the shell tokens: #12110f is the dark background, #f3efe6 the light
# one), and the capable metas. They ride on every page, bare ones
# included, so the login page is installable too. The icon and
# apple-touch-icon link tags are the favicon change's ICON_HEAD_TAGS
# above, deliberately not duplicated here.
PWA_HEAD_TAGS = (
    '<meta name="mobile-web-app-capable" content="yes">'
    '<meta name="apple-mobile-web-app-capable" content="yes">'
    '<meta name="apple-mobile-web-app-status-bar-style" content="black-translucent">'
    '<meta name="apple-mobile-web-app-title" content="Print Handy">'
    '<meta name="theme-color" content="#12110f">'
    '<link rel="manifest" href="/manifest.webmanifest">'
)

# The PWA script (#450 Phase 1): progressive enhancement only, like
# SUBMIT_SCRIPT: every page works exactly as before without it.
# Registration runs only in a secure context (HTTPS or loopback; a
# plain-HTTP LAN address never registers, and the page is unaffected),
# and persistent storage is requested so the precached offline shell
# is less likely to be evicted. The script deliberately offers no
# install affordance (#1623): the Web UI is installable through the
# browser's own install UI, and no "Install app" button or
# add-to-home-screen note is added to any page.
PWA_SCRIPT = (
    "<script>"
    "if(window.isSecureContext&&'serviceWorker' in navigator){"
    "window.addEventListener('load',function(){"
    "navigator.serviceWorker.register('/sw.js',{scope:'/'}).catch(function(){});"
    "if(navigator.storage&&navigator.storage.persist){"
    "navigator.storage.persist().catch(function(){});}});}"
    "</script>")

def _esc(value):
    return html.escape(str(value), quote=True)


# The navigation for the request being served. The server sets it once per
# request from the live settings (data.nav_for), so every page shows the
# same tabs, Data and Wrapped included while they are on, without each page
# having to pass it. Each request runs on its own thread, so one request's
# nav never leaks into another's.
REQUEST_NAV: contextvars.ContextVar = contextvars.ContextVar("print_handy_request_nav", default=None)


def _at(path, target):
    return path == target or (target != "/" and path.startswith(target + "/"))


def _nav_path(path):
    """Path the header matches against.

    ``GET /designs`` redirects to ``/chat?view=design`` (#1817). That page
    is still the Designs destination, so the Designs page strip (sliced
    files, workflow) stays on it. A plain ``/chat`` page is not that
    destination and does not show the strip.
    """
    text = str(path or "")
    bare, sep, query = text.partition("?")
    if bare == "/chat" and sep and "view=design" in query.split("&"):
        return "/designs"
    return text


def _tabs(entries):
    """The header tabs for ``entries``: [(target, label, members)] in order.

    A group's tab is its first present page (its parent, when that is on),
    so a page whose parent is switched off still has a tab of its own.
    """
    tabs, by_group = [], {}
    for target, label in entries:
        group = _GROUP_OF.get(target)
        if group in by_group:
            by_group[group][2].append((target, label))
            continue
        tab = [target, label, [(target, label)]]
        if group is not None:
            by_group[group] = tab
        tabs.append(tab)
    return tabs


def _subnav(path, tab):
    members = tab[2]
    if len(members) < 2:
        return ""
    current = max((t for t, _label in members if _at(path, t)), key=len, default=None)
    group = _GROUP_OF.get(members[0][0])
    name = NAV_GROUPS[group][0] if group else f"{tab[1]} pages"
    links = "".join(
        f'<a href="{t}"' + (' class="active" aria-current="page"' if t == current else "")
        + f">{_esc(label)}</a>" for t, label in members)
    return (f'<div class="subnav-bar"><div class="wrap">'
            f'<nav class="subnav" aria-label="{_esc(name)}">{links}</nav></div></div>')


def _header(path, theme, nav=None):
    path = _nav_path(path)
    items = []
    if nav is None:
        nav = REQUEST_NAV.get()
    sub = ""
    for tab in _tabs(NAV if nav is None else nav):
        target, label, members = tab
        active = any(_at(path, t) for t, _label in members)
        if active and not sub:
            sub = _subnav(path, tab)
        items.append(f'<a href="{target}"{" class=\"active\"" if active else ""}>'
                     f"{_esc(label)}</a>")
    return ('<header class="site"><div class="wrap">'
            '<div class="brand"><span class="tile" aria-hidden="true">PH</span>'
            f'<div><div class="name">Print Handy</div>'
            f'<div class="sub">{_esc(__version__)}</div></div></div>'
            '<nav class="header-quicklinks" aria-label="Quick links">'
            f'<a href="/config"{" class=\"active\"" if _at(path, '/config') else ''}>Settings</a>'
            f'<a href="/notifications"{" class=\"active\"" if _at(path, '/notifications') else ''}>Notifications</a></nav>'
            '<div class="chrome-right">'
            f'<nav class="pills" data-horizontal-scroll="1" aria-label="Web UI pages">{"".join(items)}</nav>'
            "</div></div></header>" + sub)


def _merge_attr_class(attrs, extra_class):
    """Merge ``extra_class`` into an HTML attribute fragment cleanly."""
    import re
    extra_class = str(extra_class or "").strip()
    attrs = str(attrs or "").strip()
    if not extra_class:
        return f" {attrs}" if attrs else ""
    match = re.search(r'\bclass=(["\'])(.*?)\1', attrs)
    if match:
        existing = match.group(2).strip()
        combined = f"{existing} {extra_class}".strip() if existing else extra_class
        updated = attrs[:match.start()] + f'class="{_esc(combined)}"' + attrs[match.end():]
        return f" {updated}"
    prefix = f'class="{_esc(extra_class)}"'
    return f" {prefix} {attrs}" if attrs else f" {prefix}"


def _parse_header(spec):
    if isinstance(spec, (tuple, list)):
        if len(spec) == 2:
            label, content = spec
            return str(label), str(content), ""
        if len(spec) == 3:
            label, content, th_attrs = spec
            return str(label), str(content), str(th_attrs or "")
    label = str(spec)
    return label, _esc(label), ""


def _parse_cell(cell):
    if isinstance(cell, dict):
        content = str(cell.get("html") or "")
        cls = str(cell.get("class") or "")
        cell_attrs = str(cell.get("attrs") or "")
        tag = str(cell.get("tag") or "td")
        if cls:
            cell_attrs = _merge_attr_class(cell_attrs, cls).strip()
        return content, cell_attrs, tag
    if isinstance(cell, tuple) and len(cell) == 2:
        return str(cell[0]), str(cell[1] or ""), "td"
    return str(cell), "", "td"


def _parse_row(row):
    if isinstance(row, dict):
        return str(row.get("attrs") or ""), row.get("cells") or (), str(row.get("section") or "body")
    return "", row, "body"


def render_table(headers, rows, *, table_class="", caption="", mobile_hidden=(),
                 scroll=True, wrap_class="", attrs=""):
    """Render one responsive data table through the shared shell helper (#1762)."""
    parsed_headers = [_parse_header(h) for h in headers]
    hidden_set = {int(i) for i in (mobile_hidden or ()) if 0 <= int(i) < len(parsed_headers)}
    th_html = []
    for idx, (_label, header_html, th_attrs) in enumerate(parsed_headers):
        merged = _merge_attr_class(th_attrs, "col-mobile-hidden" if idx in hidden_set else "")
        th_html.append(f'<th scope="col"{merged}>{header_html}</th>')
    body_rows = []
    foot_rows = []
    hidden_items = []
    for row in rows:
        row_attrs, cells, section = _parse_row(row)
        row_attr_s = f" {row_attrs.strip()}" if row_attrs.strip() else ""
        td_html = []
        row_hidden_pairs = []
        primary_preview = ""
        for idx, cell in enumerate(cells):
            content, cell_attrs, tag = _parse_cell(cell)
            label = parsed_headers[idx][0] if idx < len(parsed_headers) else ""
            if idx == 0:
                primary_preview = content
            if idx in hidden_set and label:
                row_hidden_pairs.append((label, content))
            extra_cls = "col-mobile-hidden" if idx in hidden_set else ""
            merged = _merge_attr_class(cell_attrs, extra_cls)
            if tag not in ("td", "th"):
                tag = "td"
            td_html.append(f'<{tag} data-label="{_esc(label)}"{merged}>{content}</{tag}>')
        if row_hidden_pairs:
            summary_bits = ", ".join(f"{_esc(k)}: {v}" for k, v in row_hidden_pairs)
            lead = f"{primary_preview} — " if primary_preview else ""
            hidden_items.append(f"<li>{lead}{summary_bits}</li>")
        rendered_row = f"<tr{row_attr_s}>{''.join(td_html)}</tr>"
        if section == "foot":
            foot_rows.append(rendered_row)
        else:
            body_rows.append(rendered_row)
    cue_html = ""
    if hidden_set:
        hidden_names = ", ".join(parsed_headers[i][0] or f"Column {i + 1}"
                                 for i in sorted(hidden_set))
        list_html = f'<ul class="table-hidden-list">{"".join(hidden_items)}</ul>' if hidden_items else ""
        cue_html = (
            '<details class="table-hidden-cue" data-hidden-columns-cue="1">'
            f"<summary>Compact phone view — hidden columns: {_esc(hidden_names)}</summary>"
            f"{list_html}</details>"
        )
    tbl_cls = f"data-table {table_class}".strip() if table_class else "data-table"
    tbl_attrs = _merge_attr_class(attrs, tbl_cls)
    cap_html = f"<caption>{_esc(caption)}</caption>" if caption else ""
    foot_html = f"<tfoot>{''.join(foot_rows)}</tfoot>" if foot_rows else ""
    wrap_classes = ["table-wrap"]
    if scroll:
        wrap_classes.append("table-scroll")
    if wrap_class:
        wrap_classes.extend(wrap_class.split())
    wrap_cls_s = " ".join(dict.fromkeys(wrap_classes))
    return (
        f'<div class="{_esc(wrap_cls_s)}" data-table-helper="1">'
        f"{cue_html}"
        f"<table{tbl_attrs}>{cap_html}"
        f"<thead><tr>{''.join(th_html)}</tr></thead>"
        f"<tbody>{''.join(body_rows)}</tbody>"
        f"{foot_html}</table></div>"
    )


def render_kv_table(rows, *, table_class="", caption="", scroll=False, wrap_class="", attrs=""):
    """Render a two-column key/value ``table.rows`` through the shell helper (#1762)."""
    tr_html = []
    for row in rows:
        td_attrs = ""
        if len(row) == 2:
            key, val = row
        elif len(row) == 3:
            key, val, td_attrs = row
        else:
            raise ValueError(f"kv row must have 2 or 3 items, got {len(row)}")
        attr_s = f" {str(td_attrs).strip()}" if str(td_attrs or "").strip() else ""
        tr_html.append(f'<tr><th scope="row">{_esc(key)}</th><td{attr_s}>{val}</td></tr>')
    tbl_cls = f"rows {table_class}".strip() if table_class else "rows"
    tbl_attrs = _merge_attr_class(attrs, tbl_cls)
    cap_html = f"<caption>{_esc(caption)}</caption>" if caption else ""
    wrap_classes = ["table-wrap"]
    if scroll:
        wrap_classes.append("table-scroll")
    if wrap_class:
        wrap_classes.extend(wrap_class.split())
    wrap_cls_s = " ".join(dict.fromkeys(wrap_classes))
    return (
        f'<div class="{_esc(wrap_cls_s)}" data-table-helper="1">'
        f"<table{tbl_attrs}>{cap_html}<tbody>{''.join(tr_html)}</tbody></table></div>"
    )



def render_button(label, *, kind="primary", type="submit", href=None, attrs=""):
    """Shared button or action-link hierarchy: primary, secondary, accent, or danger."""
    classes = []
    if href is not None:
        classes.append("button")
    if kind in ("secondary", "accent", "danger"):
        classes.append(kind)
    merged = _merge_attr_class(attrs, " ".join(classes))
    if href is not None:
        return (
            f'<a href="{_esc(href)}"{merged} data-component="button">'
            f"{_esc(label)}</a>"
        )
    return (
        f'<button type="{_esc(type)}"{merged} data-component="button">'
        f"{_esc(label)}</button>"
    )


def render_field(label_html, control_html, *, help_text="", error_text="", extra_html="",
                 label_for=None, field_id=None, attrs=""):
    """Shared field wrapper with label, control, error/extra notes, and help text.

    Help text is the field's own note: it sits inside the field and,
    when the control has ``label_for`` as its id, ``aria-describedby``
    points at that note.
    """
    merged = _merge_attr_class(attrs, "field")
    id_attr = f' id="{_esc(field_id)}"' if field_id else ""
    for_attr = f' for="{_esc(label_for)}"' if label_for else ""
    help_id = f"{label_for}-help" if help_text and label_for else ""
    if help_id and f'id="{label_for}"' in control_html:
        control_html = control_html.replace(
            f'id="{label_for}"',
            f'id="{label_for}" aria-describedby="{help_id}"',
            1)
    parts = [
        f'<div{merged}{id_attr} data-component="field">',
        f"<label{for_attr}>{label_html}</label> " if label_for else f"<label>{label_html}</label> ",
        control_html,
    ]
    if error_text:
        parts.append(f'<p class="error">{_esc(error_text)}</p>')
    if extra_html:
        parts.append(extra_html)
    if help_text:
        help_id_attr = f' id="{_esc(help_id)}"' if help_id else ""
        parts.append(f'<p class="help"{help_id_attr}>{_esc(help_text)}</p>')
    parts.append("</div>")
    return "".join(parts)


# Closes every ``data-phone-fold`` disclosure on a phone. They are rendered open,
# so without JavaScript nothing is out of reach. Goes after the folds it closes.
PHONE_FOLD_SCRIPT = (
    "if(window.matchMedia('(max-width: 40rem)').matches){"
    "document.querySelectorAll('details[data-phone-fold]').forEach(function(d){d.open=false;});}")


def render_disclosure(summary, body_html, *, open=False, attrs=""):
    """Shared styled disclosure component (`<details class="disclosure">`)."""
    merged = _merge_attr_class(attrs, "disclosure")
    open_attr = " open" if open else ""
    return (
        f'<details{merged} data-component="disclosure"{open_attr}>'
        f"<summary>{_esc(summary)}</summary>"
        f'<div class="disclosure-body">{body_html}</div></details>'
    )

def page(title, body, *, path="", theme=DEFAULT_THEME, chrome=True, heading=None,
         eyebrow="", banner="", nav=None, head_extra=""):
    """One full HTML document in the shared shell.

    ``title`` names the page (``Print Handy — <title>`` in the tab, and
    the default heading ``Print Handy <title>``). ``heading=""`` omits
    the heading; any other value replaces the default. ``chrome=False``
    renders the bare document (the login and token-upload pages: no
    navigation to offer). ``banner`` is inserted at the top of the content,
    above the heading. ``nav`` overrides the header navigation for this
    page only (the Data/Wrapped pages pass the extended nav when that
    feature is on, #956); the default is :data:`NAV`, unchanged for
    every existing page. ``head_extra`` is trusted markup inserted at
    the end of the head (the update status page's refresh tag, #1610).
    The source footer (#1158) is appended on every
    page, with or without chrome. Every interpolated value here is escaped by
    the callers for body content; title and heading are escaped here.
    """
    theme_attr = ' data-theme="dark"'
    parts = ["<!DOCTYPE html>\n<html lang=\"en\"", theme_attr, "><head><meta charset=\"utf-8\">"
             '<meta name="viewport" content="width=device-width, initial-scale=1">'
             f"{ICON_HEAD_TAGS}"
             f"{PWA_HEAD_TAGS}"
             f"<title>Print Handy — {_esc(title)}</title>"
             f"<style>{CSS}</style>{head_extra}</head><body>"]
    if chrome:
        parts.append(_header(path, theme, nav=nav))
    parts.append('<main><div class="wrap">')
    if banner:
        parts.append(banner)
    if eyebrow:
        parts.append(f'<p class="eyebrow">{_esc(eyebrow)}</p>')
    if heading is None:
        heading = f"Print Handy {title}"
    if heading:
        parts.append(f"<h1>{_esc(heading)}</h1>")
    parts.append(body)
    parts.append("</div></main>")
    # The AGPL expects network users to be able to get the source: one
    # small footer on every page, the bare ones included, naming the
    # running version and linking its source tree (#1158).
    parts.append('<footer class="site-footer"><div class="wrap">'
                 f'Print Handy {_esc(__version__)} is free software under the '
                 'AGPL-3.0-only license. '
                 f'<a href="{_esc(SOURCE_URL)}/tree/{_esc(__version__)}" rel="noopener">'
                 'Source for this version</a>. '
                 # The bundled detector weights are AGPL-3.0-only with a
                 # Section 7(b) attribution term that reaches any legal
                 # notice the software displays (#1965).
                 'Camera failure detection uses the '
                 '<a href="https://github.com/oliverbravery/PrintGuard" rel="noopener">'
                 'PrintGuard</a> Standard model by Oliver Bravery.</div></footer>')
    parts.append(SUBMIT_SCRIPT)
    parts.append(PWA_SCRIPT)
    parts.append("</body></html>\n")
    return "".join(parts)


__all__ = [
    "CSS", "DEFAULT_THEME", "ICON_HEAD_TAGS", "NAV", "NAV_GROUPS", "PWA_HEAD_TAGS",
    "PWA_SCRIPT", "SUBMIT_SCRIPT",
    "page", "render_button", "render_disclosure", "render_field",
    "render_kv_table", "render_table",
]
