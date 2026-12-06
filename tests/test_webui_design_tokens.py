"""Design tokens and responsive breakpoint guards for the shared Web UI shell (#1762)."""
import re
from pathlib import Path

from print_handy.webui import shell


def test_shell_defines_complete_dark_design_tokens():
    """Shared shell CSS exposes color, focus, spacing, type, radius, and layout tokens."""
    required_tokens = (
        "--color-bg",
        "--color-surface",
        "--color-surface-raised",
        "--color-ink",
        "--color-muted",
        "--color-line",
        "--color-border-strong",
        "--color-accent",
        "--color-accent-ink",
        "--color-focus",
        "--focus-ring",
        "--color-ok",
        "--color-ok-bg",
        "--color-warn",
        "--color-warn-bg",
        "--color-bad",
        "--color-bad-bg",
        "--font-sans",
        "--font-mono",
        "--space-1",
        "--space-2",
        "--space-3",
        "--space-4",
        "--space-5",
        "--space-6",
        "--text-xs",
        "--text-sm",
        "--text-base",
        "--text-lg",
        "--text-xl",
        "--radius-sm",
        "--radius-card",
        "--radius-pill",
        "--content-max",
        "--content-wide",
        "color-scheme: dark;",
    )
    for token in required_tokens:
        assert token in shell.CSS, f"missing design token {token!r} in shell.CSS"


def test_shell_defines_phone_tablet_and_desktop_breakpoints():
    """Shared shell CSS defines the three layout breakpoints (phone, tablet, desktop)."""
    assert "@media (max-width: 40rem)" in shell.CSS
    assert "@media (min-width: 40.001rem) and (max-width: 63.999rem)" in shell.CSS
    assert "@media (min-width: 64rem)" in shell.CSS
    assert ".two-col" in shell.CSS


def test_shell_removes_global_overflow_wrap_and_keeps_single_focus_rule():
    """Global td/th and phone body overflow-wrap: anywhere are removed in favor of explicit classes."""
    assert "td, th { overflow-wrap: anywhere" not in shell.CSS
    assert "body { overflow-wrap: anywhere" not in shell.CSS
    assert ".dash-card p { overflow-wrap: anywhere" not in shell.CSS
    assert ".wrap-anywhere { overflow-wrap: anywhere; }" in shell.CSS
    focus_rules = re.findall(r"(?m)^:focus-visible\s*\{", shell.CSS)
    assert len(focus_rules) == 1, f"expected single base :focus-visible rule, found {len(focus_rules)}"


def test_other_webui_pages_do_not_duplicate_tokens_or_breakpoints():
    """Only shell.py (and standalone offline share_export.py) define :root tokens or width breakpoints."""
    webui_dir = Path(__file__).resolve().parent.parent / "print_handy" / "webui"
    for path in sorted(webui_dir.glob("*.py")):
        if path.name in {"shell.py", "share_export.py"}:
            continue
        text = path.read_text(encoding="utf-8")
        assert ":root {" not in text, f"{path.name} duplicates :root tokens"
        assert "@media (" not in text, f"{path.name} duplicates @media breakpoints"

def test_shell_header_nav_single_row_scroll_and_aligned_quicklinks():
    """Header drops theme-toggle right padding, aligns quicklinks to content edge, and scrolls tabs in one phone row."""
    assert "padding-right: 12rem" not in shell.CSS
    assert ".header-quicklinks { display: flex; flex-wrap: wrap; gap: 0.375rem; margin-left: auto; }" in shell.CSS
    assert ".chrome-right { display: flex; flex-wrap: wrap; align-items: center; gap: 0.5rem; flex-basis: 100%; min-width: 0; }" in shell.CSS

    phone_css = shell.CSS[shell.CSS.index("@media (max-width: 40rem)"):].split("\n}\n")[0]
    assert "nav.pills { width: 100%; }" in phone_css
    assert "header.site nav.pills { flex-wrap: nowrap; overflow-x: auto;" in phone_css
    assert "header.site nav.pills a { flex: 0 0 auto; white-space: nowrap; }" in phone_css

    rendered = shell.page("Status", "<p>ok</p>", path="/")
    assert 'nav class="pills" data-horizontal-scroll="1"' in rendered
    assert 'class="header-quicklinks"' in rendered
    assert 'href="/config"' in rendered
    assert 'href="/notifications"' in rendered
