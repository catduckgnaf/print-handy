"""Connect a site on the Sources page: paste a login token in the Web UI.

The form saves through the same check and writer as chat's connect flow
(site_accounts.accept_pasted / save_token), so the value never enters a
chat transcript. Runs through the real Web UI server with HOME in tmp.
"""
import base64
import html
import http.client
import json
import re
import threading
import time
import urllib.parse
from pathlib import Path

import pytest

from print_handy import settings
from print_handy.core import site_accounts
from print_handy.webui import server


def _jwt(exp):
    def part(obj):
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).decode().rstrip("=")
    return f"{part({'alg': 'HS256'})}.{part({'exp': exp})}.signature-part"


@pytest.fixture
def served(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    for acc in site_accounts.LOGIN_SITES.values():
        monkeypatch.delenv(acc.env_name, raising=False)
    local = tmp_path / "local.yaml"
    local.write_text(f"paths:\n  state_home: {tmp_path}/hermes\n"
                     "webui:\n  enabled: true\n  port: 8765\n")
    data = settings.load(local=local, environ={})
    httpd = server.make_server(data, environ={}, port=0, snapshot_func=lambda: {})
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield httpd
    httpd.shutdown()
    httpd.server_close()


def _call(httpd, method, path, body=None, headers=None):
    conn = http.client.HTTPConnection("127.0.0.1", httpd.server_address[1], timeout=20)
    try:
        conn.request(method, path, body=body, headers=headers or {})
        response = conn.getresponse()
        return response.status, response, response.read().decode("utf-8", "replace")
    finally:
        conn.close()


def _connect(httpd, site, token):
    status, response, page = _call(httpd, "GET", "/sources")
    assert status == 200
    csrf = re.search(r'name="_csrf" value="([^"]+)"', page).group(1)
    cookie = (response.getheader("Set-Cookie") or "").split(";", 1)[0]
    body = urllib.parse.urlencode({"_csrf": csrf, "site": site, "token": token})
    return _call(httpd, "POST", "/sources/connect", body=body, headers={
        "Content-Type": "application/x-www-form-urlencoded", "Cookie": cookie})


def test_every_login_site_has_its_walkthrough_and_a_masked_box(served):
    status, _, page = _call(served, "GET", "/sources")
    assert status == 200 and 'id="connect"' in page
    for acc in site_accounts.LOGIN_SITES.values():
        assert f'<details class="disclosure wrap-anywhere" id="connect-{acc.site}"' in page
        section = page.split(f'id="connect-{acc.site}"', 1)[1].split("</details>", 1)[0]
        assert "Not connected" in section
        assert f'name="site" value="{acc.site}"' in section
        assert 'name="token" type="password"' in section
        assert site_accounts.display_path(acc.site) in section
    printables = page.split('id="connect-printables"', 1)[1].split("</details>", 1)[0]
    assert "<code>auth.access_token</code>" in printables
    assert '<a href="https://www.printables.com"' in printables


def test_a_pasted_token_is_saved_and_never_shown(served):
    token = _jwt(time.time() + 3600)
    status, response, _ = _connect(served, "printables", "auth.access_token=" + token + "; other=x")
    assert status == 303 or status == 302
    location = response.getheader("Location")
    assert location.startswith("/sources?connected=printables")
    assert site_accounts.token_path("printables").read_text(encoding="utf-8").strip() == token
    _, _, page = _call(served, "GET", location)
    assert "Printables connected" in page and token not in page
    section = page.split('id="connect-printables"', 1)[1].split("</details>", 1)[0]
    assert "Connected" in section and ">Replace<" in section


@pytest.mark.parametrize("value, reason", [
    ("hello there", "doesn't look like a Printables token"),
    (None, "has already expired"),
])
def test_a_bad_value_is_refused_with_the_reason_and_not_saved(served, value, reason):
    value = value or _jwt(time.time() - 60)
    status, _, page = _connect(served, "printables", value)
    page = html.unescape(page)
    assert status == 400 and reason in page
    assert "cancel" not in page.split('class="error">', 1)[1].split("</p>", 1)[0]
    assert value not in page
    assert not site_accounts.token_path("printables").exists()
    assert 'id="connect-printables" open' in page


def test_an_unknown_site_is_refused(served):
    status, _, page = _connect(served, "grabcad", "x" * 40)
    assert status == 400 and "not a site Print Handy connects to" in page
