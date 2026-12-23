"""Explicit GET route inventory and rendered-page samples for routes.py."""

# Route pattern -> response class. Keep every pattern from routes.py in exactly
# one mapping. Rendered pages are sampled below at all three viewport sizes.
PAGE_PATTERNS = {
    "/login": "HTML page", "/offline": "HTML page", "/u/*": "HTML token page",
    "/walkthrough": "HTML page", "/": "HTML dashboard", "/data": "HTML page",
    "/wrapped": "HTML page", "/firmware": "HTML page", "/cost": "HTML page",
    "/spools": "HTML page", "/printers": "HTML page", "/printers/*/screen": "HTML page",
    "/spools/*": "HTML page", "/config": "HTML page", "/notifications": "HTML page",
    "/printer-settings": "HTML page",
    "/chat": "HTML page", "/chat/clear": "HTML confirmation page",
    "/workflow": "HTML page", "/upload": "HTML page",
    "/convert": "HTML page",
    "/sources": "HTML page", "/designs/*": "HTML page",
    "/sliced": "HTML page", "/external-intake": "HTML page",
    "/firmware/update": "HTML confirmation or redirect (HTML navigation route)",
    "/firmware/channel": "HTML confirmation or redirect (HTML navigation route)",
    "/conversion-report/*": "HTML report for browser navigation; plain text by query",
}
NON_PAGE_PATTERNS = {
    "/healthz": "JSON health probe", "/setup": "redirect", "/favicon.ico": "binary icon",
    "/static/*": "static/binary asset", "/manifest.webmanifest": "JSON manifest",
    "/manifest.json": "JSON manifest alias", "/sw.js": "service worker JavaScript",
    "/designs": "redirect to /chat?view=design", "/api/status": "JSON API",
    "/api/printers": "JSON API", "/diagnostics/download": "binary download",
    "/api/data": "JSON/data API", "/api/wrapped": "JSON/data API",
    "/wrapped/video-file": "binary download", "/api/wrapped/video-status": "JSON API",
    "/wrapped/reel-file": "binary download", "/api/wrapped/reel-status": "JSON API",
    "/api/cost": "JSON API alias", "/readyz": "JSON readiness probe",
    "/api/printers/*": "JSON API", "/chat/state": "JSON API", "/workflow/state": "JSON API",
    "/firmware/update/status": "JSON API", "/firmware/channel/status": "JSON API",
    "/workflow/download/*": "binary download",
    "/convert/file/*": "sliced-file download for one conversion",
    "/sliced/*": "plate attachment (the page is /sliced)",
    "/settings-report/*": "JSON download", "/editable-export/*": "binary/config download",
    "/slice-result/*": "JSON API", "/u1-feasibility/*": "JSON API",
    "/api/v1/*": "versioned JSON API", "/api/v1/events": "server-sent event stream",
    "/chat/live": "chat transcript HTML fragment for the in-place poll",
    "/data/restock.csv": "CSV download",
    "*": "catch-all not-found response",
}

# Pattern -> (browser URL, required body text), not just status 200. A
# required selector takes the place of text where a form/image is the contract.
PAGE_ROUTES = {
    "/login": ("/login", None), "/offline": ("/offline", "Try Reconnecting"),
    "/walkthrough": ("/walkthrough", None), "/": ("/", "Flashforge AD5X"),
    "/data": ("/data", "Synthetic AD5X"), "/wrapped": ("/wrapped", None),
    "/firmware": ("/firmware?printer=fixture-klipper", "v0.12.0-310"),
    "/firmware/update": ("/firmware/update?printer=fixture-klipper&component=klipper", "Update now"),
    "/firmware/channel": ("/firmware/channel?printer=fixture-klipper&component=klipper",
                          "Switch klipper to"),
    "/cost": ("/cost", None),
    # The audit adds a second printer, so /spools is the picker, not a redirect.
    "/spools": ("/spools", "Pick the printer"),
    "/printers": ("/printers", "Fixture Klipper"),
    "/config": ("/config", None), "/notifications": ("/notifications", "Notification settings"),
    "/printer-settings": ("/printer-settings", None),
    "/chat": ("/chat", "Slice summary"), "/workflow": ("/workflow", None),
    "/chat/clear": ("/chat/clear", "Delete chat history"),
    "/upload": ("/upload", None), "/convert": ("/convert", "Convert a model"),
    "/sources": ("/sources", None),
    "/sliced": ("/sliced", "Long synthetic archive job title"),
    "/external-intake": ("/external-intake", None),
    "/u/*": ("/u/{grant}", "Upload a model file"),
    "/spools/*": ("/spools/{printer}", "Pink, PLA · #20 · 866 g left"),
    "/designs/*": ("/designs/seeded-design-000001", "Synthetic design session 1"),
    "/printers/*/screen": ("/printers/{printer}/screen", None),
    "/conversion-report/*": ("/conversion-report/seeded-multiplate", "layer_height"),
}
PAGE_SELECTORS = {
    "/login": 'input[name="token"]',
    "/walkthrough": 'input[name="step"][value="printer"]',
    "/printers/*/screen": "img#printer-screen",
}
VIEWPORTS = ((375, 812, "mobile"), (768, 1024, "tablet"), (1440, 900, "desktop"))


def measure_layout(page):
    return page.evaluate("""() => {
      const doc = document.documentElement;
      const describe = e => ({tag: e.tagName, id: e.id, name: e.getAttribute('name'),
        href: e.getAttribute('href'), cls: String(e.className).slice(0, 100),
        text: (e.getAttribute('aria-label') || e.innerText || '').trim().slice(0, 80)});
      const inScroller = e => e.closest('[data-horizontal-scroll], .table-scroll, .overflow-x-auto');
      const hasOwnScroll = e => getComputedStyle(e).overflowX === 'auto' ||
        getComputedStyle(e).overflowX === 'scroll';
      const visible = e => {
        const r = e.getBoundingClientRect();
        return r.width > 0 && r.height > 0 && getComputedStyle(e).visibility === 'visible';
      };
      const overflow = [...document.querySelectorAll('body *')].filter(visible)
        .filter(e => !inScroller(e) && !hasOwnScroll(e) &&
          e.getBoundingClientRect().right > innerWidth + 2)
        .map(e => ({...describe(e), scroll: e.scrollWidth, client: e.clientWidth}));
      const oneChar = [...document.querySelectorAll('body *')].filter(visible)
        .filter(e => e.children.length === 0 && /[A-Za-z]{4,}/.test(e.innerText || ''))
        .filter(e => { const r = e.getBoundingClientRect(); return r.height > r.width * 5; })
        .map(describe);
      const inlineLink = e => e.matches('a') && getComputedStyle(e).display === 'inline'
        && !e.closest('nav, header') && !e.matches('.button, [role=button]');
      const interactive = 'a[href], button, input:not([type=hidden]), select, textarea, summary, [role=button]';
      // A checkbox or radio is toggled by a tap on its <label> too, so its tap
      // target is the larger of its own box and any visible label's box. Each
      // candidate box must still be at least 44x44 on its own.
      const hitBox = e => {
        const own = e.getBoundingClientRect();
        if (!e.matches('input[type=checkbox], input[type=radio]')) return {box: own, via: 'self'};
        const labels = [...(e.labels || [])].filter(visible).map(l => l.getBoundingClientRect());
        const best = [own, ...labels].reduce((a, b) =>
          Math.min(b.width, b.height) > Math.min(a.width, a.height) ? b : a);
        return {box: best, via: best === own ? 'self' : 'label'};
      };
      const smallTargets = [...document.querySelectorAll(interactive)].filter(visible)
        .filter(e => !inlineLink(e) && !e.matches(':disabled, [aria-disabled=true]'))
        .map(e => { const {box, via} = hitBox(e);
          return {...describe(e), width: box.width, height: box.height, via}; })
        .filter(e => e.width < 44 || e.height < 44);
      return {docWidth: doc.scrollWidth, overflow, oneChar, smallTargets};
    }""")


def measure_content(page):
    """What a person could not read on the page, measured from the text itself.

    ``measure_layout`` asks whether boxes fit the window. This asks whether
    the words inside them can be read, for every visible text node:

    * ``clipped``: text runs past a box that hides its overflow;
    * ``offscreen``: text (a table header, a column) is outside a box that
      scrolls sideways. A ``nav`` strip of tabs is meant to scroll;
    * ``escapes``: text runs past the edge of its own card or table cell;
    * ``brokenWords``: a word of up to 24 letters, digits or underscores is
      split over two lines. Longer runs, code and ids may break;
    * ``hiddenCells``: a table cell a phone hides without the shared cue;
    * ``strayHelp``: a field's help is not nearer to its own control (or
      that control's note) than to whatever follows the field.

    ``counts`` says how much was looked at, so a pass cannot be an empty page.
    """
    return page.evaluate(r"""() => {
      const out = {clipped: [], offscreen: [], escapes: [], brokenWords: [],
                   hiddenCells: [], strayHelp: []};
      const counts = {texts: 0, words: 0, headers: 0, helps: 0};
      const shown = e => e.checkVisibility({visibilityProperty: true}) &&
        e.getBoundingClientRect().width > 0;
      const name = e => e.tagName.toLowerCase() + (e.id ? '#' + e.id : '') +
        (typeof e.className === 'string' && e.className ? '.' + e.className.split(/\s+/).join('.') : '');
      const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
      for (let node = walker.nextNode(); node; node = walker.nextNode()) {
        const parent = node.parentElement;
        if (!node.data.trim() || !parent || parent.closest('script, style, noscript, textarea, select, svg')
            || !shown(parent)) continue;
        const range = document.createRange();
        range.selectNodeContents(node);
        const rects = [...range.getClientRects()].filter(r => r.width > 0 && r.height > 0);
        if (!rects.length) continue;
        counts.texts += 1;
        const left = Math.min(...rects.map(r => r.left)), right = Math.max(...rects.map(r => r.right));
        const top = Math.min(...rects.map(r => r.top)), bottom = Math.max(...rects.map(r => r.bottom));
        const text = node.data.trim().slice(0, 80);
        for (let box = parent; box && box !== document.body; box = box.parentElement) {
          const style = getComputedStyle(box), edge = box.getBoundingClientRect();
          if (style.display === 'inline') continue;
          const past = left < edge.left - 1 || right > edge.right + 1;
          const below = top < edge.top - 1 || bottom > edge.bottom + 1;
          const hides = v => v === 'hidden' || v === 'clip';
          if ((hides(style.overflowX) && past) || (hides(style.overflowY) && below)) {
            out.clipped.push({text, box: name(box)}); break;
          }
          if (['auto', 'scroll'].includes(style.overflowX) && past) {
            if (!box.matches('nav')) out.offscreen.push({text, box: name(box)});
            break;
          }
        }
        const card = parent.closest('.card, details.disclosure, td, th, .notice, .toast, .banner, fieldset');
        if (card) {
          const edge = card.getBoundingClientRect();
          if ((left < edge.left - 1 || right > edge.right + 1) && !parent.closest('nav')) {
            out.escapes.push({text, box: name(card)});
          }
        }
        if (parent.closest('code, pre, .mono')) continue;
        for (const word of node.data.matchAll(/[A-Za-z0-9_]+/g)) {
          if (word[0].length < 2 || word[0].length > 24) continue;
          counts.words += 1;
          const part = document.createRange();
          part.setStart(node, word.index);
          part.setEnd(node, word.index + word[0].length);
          const tops = [...part.getClientRects()].filter(r => r.width > 0).map(r => r.top);
          if (tops.length && Math.max(...tops) - Math.min(...tops) > 3) {
            out.brokenWords.push({word: word[0], text, box: name(parent)});
          }
        }
      }
      for (const head of document.querySelectorAll('th')) if (shown(head)) counts.headers += 1;
      for (const table of document.querySelectorAll('table')) {
        if (!shown(table)) continue;
        const cue = table.parentElement.querySelector('.table-hidden-cue');
        if (cue && shown(cue)) continue;
        for (const cell of table.querySelectorAll('tbody td, tbody th')) {
          if (cell.textContent.trim() && getComputedStyle(cell).display === 'none') {
            out.hiddenCells.push({text: cell.textContent.trim().slice(0, 80)});
          }
        }
      }
      for (const field of document.querySelectorAll('.field')) {
        const help = field.querySelector(':scope > .help');
        const controls = [...field.querySelectorAll('input:not([type=hidden]), select, textarea')].filter(shown);
        if (!help || !shown(help) || !controls.length) continue;
        counts.helps += 1;
        const box = help.getBoundingClientRect();
        // A note between the control and the help belongs to the same field.
        const before = [...controls, ...[...field.children].filter(e => e !== help && shown(e))]
          .map(e => e.getBoundingClientRect().bottom).filter(bottom => bottom <= box.top + 1);
        const own = before.length ? box.top - Math.max(...before) : -Infinity;
        let next = field.nextElementSibling;
        while (next && !shown(next)) next = next.nextElementSibling;
        const away = next ? next.getBoundingClientRect().top - box.bottom : Infinity;
        if (own < -1 || own + 4 > away) out.strayHelp.push({text: help.textContent.slice(0, 80), own, away});
      }
      return {...out, counts};
    }""")


def content_problems(page):
    """Only the findings of :func:`measure_content`; empty when the page is readable."""
    return {kind: found for kind, found in measure_content(page).items()
            if kind != "counts" and found}


def assert_route_inventory():
    import ast
    from pathlib import Path

    source = Path(__file__).resolve().parents[1] / "print_handy/webui/routes.py"
    tree = ast.parse(source.read_text(encoding="utf-8"))
    actual = {node.args[0].value for node in ast.walk(tree)
              if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
              and node.func.id == "_get" and node.args
              and isinstance(node.args[0], ast.Constant)}
    page_patterns = set(PAGE_PATTERNS)
    non_page_patterns = set(NON_PAGE_PATTERNS)
    assert page_patterns.isdisjoint(non_page_patterns), "GET route classification overlap"
    assert actual == page_patterns | non_page_patterns, (
        f"GET route inventory drift: unclassified={sorted(str(item) for item in actual - page_patterns - non_page_patterns)}, "
        f"stale={sorted(str(item) for item in (page_patterns | non_page_patterns) - actual)}")
