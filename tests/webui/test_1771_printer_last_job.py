"""#1771 Printers: each card names the printer's last job from the print records."""
import http.client
import json
import threading

from print_handy import settings
from print_handy.webui import server

TOKEN = "printers-last-job-1771"

# No printer address is configured, so the live read fails before any
# network and both printers read unavailable.
ROSTER = """\
printers:
  - id: workshop-ad5x
    name: Workshop
    model: flashforge.ad5x
  - id: garage-ad5x
    name: Garage
    model: flashforge.ad5x
"""


def _record(vault, number, title, started, completed, printer="Workshop"):
    prints = vault / "Prints"
    prints.mkdir(parents=True, exist_ok=True)
    (prints / f"print-{number:04d}.json").write_text(json.dumps({
        "print_number": number, "title": title, "status": "completed", "success": True,
        "printer": printer, "gcode_file": f"{title.lower()}.gcode",
        "started_at": started, "completed_at": completed}), encoding="utf-8")


def _serve(tmp_path):
    local = tmp_path / "local.yaml"
    local.write_text(f"paths:\n  state_home: {tmp_path}/hermes\n  records_vault: {tmp_path}/vault\n"
                     f"webui:\n  enabled: true\n  port: 8765\n{ROSTER}")
    # The Printers page reloads the roster from the settings files, so the
    # environment names this file too.
    environ = {"WEBUI_ACCESS_TOKEN": TOKEN, "PRINT_HANDY_CONFIG": str(local)}
    data = settings.load(local=local, environ=environ)
    httpd = server.make_server(data, environ=environ, port=0, snapshot_func=lambda: {})
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd


def _get(httpd, path):
    conn = http.client.HTTPConnection("127.0.0.1", httpd.server_address[1], timeout=10)
    try:
        conn.request("GET", path, headers={server.TOKEN_HEADER: TOKEN})
        resp = conn.getresponse()
        return resp.status, resp.read().decode("utf-8", "replace")
    finally:
        conn.close()


def test_printer_card_and_status_api_name_the_last_finished_job(tmp_path):
    vault = tmp_path / "vault"
    _record(vault, 1, "Calibration cube", "2026-03-01T09:00:00Z", "2026-03-01T10:00:00Z")
    _record(vault, 2, "Benchy", "2026-03-02T09:00:00Z", "2026-03-02T10:30:00Z")
    httpd = _serve(tmp_path)
    try:
        code, page = _get(httpd, "/printers")
        assert code == 200
        cards = page.split('class="card printer-card"')
        workshop = cards[1]
        garage = cards[2].split('<h2 id="add">')[0]
        assert "Workshop" in workshop and "Garage" in garage
        assert "Last job: Benchy" in workshop
        assert "Calibration cube" not in workshop
        # A printer with no finished record keeps the unavailable state and its reason.
        assert "Unavailable" in garage
        assert "Last job:" not in garage
        assert "no Moonraker URL is configured" in garage

        code, body = _get(httpd, "/api/printers/workshop-ad5x/status")
        assert code == 200
        payload = json.loads(body)
        assert payload["last_job"] == {"title": "Benchy", "status": "completed",
                                       "completed_at": "2026-03-02T10:30:00Z"}
        code, body = _get(httpd, "/api/printers/garage-ad5x/status")
        assert code == 200
        assert json.loads(body)["last_job"] is None
    finally:
        httpd.shutdown()
        httpd.server_close()
