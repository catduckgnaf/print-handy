"""#2036: an unreachable printer costs a page one read, not one per printer.

Four roster printers, two models with two printers each, on their own
Moonraker addresses. The real routes run end to end; only the two calls
that would leave the process are replaced: the live status read and the
screen discovery. Two printers hang until a short fake timeout, so the
tests can tell a page that waits for each hung printer in turn from one
that waits for them side by side. Nothing here touches a network.
"""
import http.client
import re
import tempfile
import threading
import time
from pathlib import Path

from print_handy import settings
from print_handy.webui import dashboard, screen, server, status

# One fake read timeout. Real reads time out after seconds; this stays
# short so the suite is quick, and the bounds below leave a slow runner
# a full timeout of slack.
TIMEOUT_S = 0.75

FLEET = (("ph2036-alpha", "Alpha", "klipper.generic"),
         ("ph2036-bravo", "Bravo", "klipper.generic"),
         ("ph2036-charlie", "Charlie", "flashforge.ad5x"),
         ("ph2036-delta", "Delta", "flashforge.ad5x"))
HUNG = ("ph2036-alpha", "ph2036-charlie")  # the default printer is one of them


def _url(printer_id):
    return f"http://{printer_id}.invalid:7125"


class FakeFleet:
    """The live read and the screen discovery for the four printers.

    A hung printer blocks until TIMEOUT_S and then fails the way an
    unanswered socket does. Every read is counted, and the number of
    hung reads waiting at once is kept, so a test can prove they
    overlapped without trusting the clock alone.
    """

    def __init__(self, hung=HUNG, live=None):
        self.hung = set(hung)
        self.live = live or {}
        self.by_url = {_url(pid): pid for pid, _name, _model in FLEET}
        self.lock = threading.Lock()
        self.status_reads = []
        self.waiting = 0
        self.peak_waiting = 0
        self.never = threading.Event()

    def _hang(self):
        with self.lock:
            self.waiting += 1
            self.peak_waiting = max(self.peak_waiting, self.waiting)
        try:
            self.never.wait(TIMEOUT_S)
        finally:
            with self.lock:
                self.waiting -= 1
        raise TimeoutError("timed out")

    def read(self, adapter, view):
        printer_id = self.by_url[view["services"]["moonraker_url"]]
        with self.lock:
            self.status_reads.append(printer_id)
        if printer_id in self.hung:
            self._hang()
        return dict(self.live.get(printer_id)
                    or {"state": "standby", "filename": "", "hotend_c": 21.0, "bed_c": 20.0})

    def discover(self, moonraker_url, **_kwargs):
        if self.by_url.get(moonraker_url.rstrip("/")) in self.hung:
            self._hang()
        return []


def _install(monkeypatch, fleet):
    monkeypatch.setattr(status, "read_live_status", fleet.read)
    monkeypatch.setattr(screen, "discover_webcams", fleet.discover)
    monkeypatch.setattr(screen, "_discovery_cache", {})
    # The temperature graph is process wide; a fresh one keeps two page
    # loads in one test comparable.
    monkeypatch.setattr(dashboard, "HISTORY", dashboard.TempHistory())


def _load(tmp, fleet=FLEET):
    local = Path(tmp) / "local.yaml"
    roster = "".join(f"  - id: {pid}\n    name: {name}\n    model: {model}\n"
                     f"    moonraker_url: {_url(pid)}\n" for pid, name, model in fleet)
    local.write_text(f"paths:\n  state_home: {tmp}/hermes\n  records_vault: {tmp}/vault\n"
                     "webui:\n  enabled: true\n  port: 8765\n"
                     "printers:\n" + roster)
    environ = {"PRINT_HANDY_CONFIG": str(local)}
    return environ, settings.load(environ=environ)


def _serve(tmp, **funcs):
    environ, data = _load(tmp)
    snap = status.snapshot(data, environ=environ, heartbeat=None, checks=[],
                           probe=lambda url: (None, "not probed"))
    httpd = server.make_server(data, environ=environ, port=0,
                               snapshot_func=lambda: snap, **funcs)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd


def _get(httpd, path):
    conn = http.client.HTTPConnection("127.0.0.1", httpd.server_address[1], timeout=60)
    try:
        started = time.monotonic()
        conn.request("GET", path)
        response = conn.getresponse()
        body = response.read().decode()
        return response.status, body, time.monotonic() - started
    finally:
        conn.close()


def _cards(page):
    """Each dashboard card's HTML, in page order."""
    return re.findall(r'<section class="card dash-card[^"]*">.*?</section>', page, re.S)


def _stop(httpd):
    httpd.shutdown()
    httpd.server_close()


def test_status_page_waits_for_hung_printers_side_by_side(monkeypatch):
    fleet = FakeFleet()
    _install(monkeypatch, fleet)
    with tempfile.TemporaryDirectory() as tmp:
        httpd = _serve(tmp)
        try:
            code, page, elapsed = _get(httpd, "/")
        finally:
            _stop(httpd)
    assert code == 200
    # Each hung printer costs its screen check and its status read, and
    # the default printer was read twice. One after another that is five
    # timeouts; side by side it is one plus the page's own work.
    assert elapsed < 2 * TIMEOUT_S, elapsed
    assert fleet.peak_waiting >= 2
    # One live read per printer: the overall card reuses the default
    # printer's dashboard read instead of reading it a second time.
    assert sorted(fleet.status_reads) == sorted(pid for pid, _n, _m in FLEET)
    cards = _cards(page)
    assert [re.search(r"<h2>(.*?)</h2>", card).group(1) for card in cards] == [
        "Alpha", "Bravo", "Charlie", "Delta"]
    for card in cards:
        hung = any(f">{name}<" in card for pid, name, _m in FLEET if pid in HUNG)
        assert ("Printer unavailable" in card) is hung, card[:200]


def test_printers_page_waits_for_hung_printers_side_by_side(monkeypatch):
    fleet = FakeFleet()
    _install(monkeypatch, fleet)
    with tempfile.TemporaryDirectory() as tmp:
        httpd = _serve(tmp)
        try:
            code, page, elapsed = _get(httpd, "/printers")
        finally:
            _stop(httpd)
    assert code == 200
    # Two hung printers, each with a screen check and a status read: four
    # timeouts one after another, one side by side.
    assert elapsed < 2 * TIMEOUT_S, elapsed
    assert fleet.peak_waiting >= 2
    assert sorted(fleet.status_reads) == sorted(pid for pid, _n, _m in FLEET)
    order = [page.index(f"<h3>{name}") for _pid, name, _m in FLEET]
    assert order == sorted(order)
    assert page.count('<p class="job-line">Unavailable</p>') == len(HUNG)
    assert page.count('<p class="job-line">Idle</p>') == len(FLEET) - len(HUNG)


def test_a_healthy_fleet_renders_the_same_pages_as_one_read_at_a_time(monkeypatch):
    live = {"ph2036-alpha": {"state": "printing", "filename": "benchy.gcode",
                             "progress": 0.42, "hotend_c": 210.0, "bed_c": 60.0,
                             "hotend_target_c": 210, "bed_target_c": 60,
                             "layer": 30, "total_layers": 100, "remaining_min": 25}}
    pages = {}
    for workers in (1, 8):
        _install(monkeypatch, FakeFleet(hung=(), live=live))
        # One worker reads the printers one after another, in roster order.
        monkeypatch.setattr(status, "_READ_WORKERS", workers, raising=False)
        with tempfile.TemporaryDirectory() as tmp:
            httpd = _serve(tmp)
            try:
                pages[workers] = [_get(httpd, path)[:2] for path in ("/", "/printers")]
            finally:
                _stop(httpd)
    # The form token differs per server; everything else is the same.
    token = re.compile(r'(name="_csrf"|id="dash-csrf") value="[^"]*"')
    for (code_a, page_a), (code_b, page_b) in zip(pages[1], pages[8], strict=True):
        assert code_a == code_b == 200
        assert token.sub("", page_a) == token.sub("", page_b)
    status_page = pages[8][0][1]
    # The overall card's job: its readable name, with the file name as the title (#2080).
    assert '<p class="job-line" title="benchy.gcode">benchy</p>' in status_page
    assert [re.search(r"<h2>(.*?)</h2>", card).group(1) for card in _cards(status_page)] == [
        "Alpha", "Bravo", "Charlie", "Delta"]


def test_one_failed_read_loses_only_its_own_card(monkeypatch):
    _install(monkeypatch, FakeFleet(hung=()))
    names = {pid: name for pid, name, _m in FLEET}

    def status_for(printer_id):
        if printer_id == "ph2036-bravo":
            raise RuntimeError("status function exploded")
        state = "unavailable" if printer_id == "ph2036-charlie" else "standby"
        return 200, {"ok": True, "id": printer_id, "name": names[printer_id],
                     "status": {"state": state, "hotend_c": 21.0, "bed_c": 20.0}}

    def spools_for(printer_id):
        if printer_id == "ph2036-delta":
            raise RuntimeError("spool function exploded")
        return 503, {"ok": False, "reason": "Spoolman is not set up yet."}

    with tempfile.TemporaryDirectory() as tmp:
        httpd = _serve(tmp, printer_status_func=status_for, spools_view_func=spools_for)
        try:
            code, page, _elapsed = _get(httpd, "/")
        finally:
            _stop(httpd)
    assert code == 200
    cards = _cards(page)
    assert len(cards) == 4
    alpha, bravo, charlie, delta = cards
    assert ">Alpha<" in alpha and "Printer unavailable" not in alpha
    assert ">Bravo<" in bravo and dashboard.UNREACHABLE_TEXT in bravo
    assert ">Charlie<" in charlie and "Printer unavailable" in charlie
    assert ">Delta<" in delta and "Printer unavailable" not in delta
    assert "Spoolman did not answer." in delta
    assert "exploded" not in page


def test_a_dashboard_with_more_hung_reads_than_eight_waits_one_timeout():
    # Seven printers, all hung: 21 screen, status and spool reads, more
    # than the eight a fixed pool once ran at a time. In waves of eight
    # that is three timeouts; side by side it is one.
    fleet = [(f"ph2036-p{n}", f"Printer {n}", "klipper.generic") for n in range(1, 8)]
    failing = "ph2036-p4"
    never = threading.Event()

    def hang():
        never.wait(TIMEOUT_S)

    def screen_for(printer_id):
        hang()
        return True

    def status_for(printer_id):
        hang()
        if printer_id == failing:
            raise TimeoutError("timed out")
        return 200, {"name": printer_id.upper(),
                     "status": {"state": "standby", "hotend_c": 21.0, "bed_c": 20.0}}

    def spools_for(printer_id):
        hang()
        return 200, {"ok": True, "slots": [{"slot": printer_id}], "shelf": []}

    with tempfile.TemporaryDirectory() as tmp:
        _environ, data = _load(tmp, fleet)
        started = time.monotonic()
        built = dashboard.build_dashboard(
            data, status_for=status_for, spools_for=spools_for, screen_for=screen_for,
            history=dashboard.TempHistory(), hardware_for=lambda _printer_id: None)
        elapsed = time.monotonic() - started
    assert elapsed < 2 * TIMEOUT_S, elapsed
    cards = built["cards"]
    assert [card["id"] for card in cards] == [pid for pid, _n, _m in fleet]
    for card in cards:
        # The screen and spool reads of the failing printer still land.
        assert card["screen"] is True
        assert card["spools"] == {"slots": [{"slot": card["id"]}], "shelf": []}
        if card["id"] == failing:
            assert card["state"] == "unavailable"
            assert card["detail"] == dashboard.UNREACHABLE_TEXT
        else:
            assert card["state"] == "standby"
            assert card["name"] == card["id"].upper()


def test_reads_past_the_ceiling_keep_their_results(monkeypatch):
    # #2074: a batch larger than the thread ceiling. The first two reads
    # hang and hold both threads; the rest queue behind them. A queued
    # read is waited for like any other, so the healthy ones still report
    # and none reads as a timeout just for having waited its turn, even
    # where an old shared deadline would have run out long before.
    monkeypatch.setattr(status, "_READ_WORKERS", 2)
    monkeypatch.setattr(status, "_QUEUED_READ_WAIT_S", 0.01, raising=False)
    never = threading.Event()

    def call(name, *, hangs=False, fails=False):
        def read():
            # A healthy read still takes a moment to answer.
            never.wait(TIMEOUT_S if hangs else 0.1)
            if fails:
                raise ConnectionError(f"{name} refused")
            return name
        return read

    outcomes = status.read_each([call("a", hangs=True), call("b", hangs=True, fails=True),
                                 call("c"), call("d", fails=True), call("e")])
    assert len(outcomes) == 5
    assert outcomes[0] == ("a", None)
    assert outcomes[1][0] is None and isinstance(outcomes[1][1], ConnectionError)
    assert outcomes[2] == ("c", None)
    assert outcomes[3][0] is None and isinstance(outcomes[3][1], ConnectionError)
    assert outcomes[4] == ("e", None)


def test_a_25_printer_dashboard_of_hung_reads_waits_one_timeout():
    # #2074: 25 printers with every read hung: 75 reads, past the 64
    # threads a batch once allowed. They all start at once, so the batch
    # costs one timeout, not a second wave for the reads that queued, and
    # every read's own answer comes back.
    never = threading.Event()

    def call(n):
        def read():
            never.wait(TIMEOUT_S)
            return n
        return read

    started = time.monotonic()
    outcomes = status.read_each([call(n) for n in range(75)])
    elapsed = time.monotonic() - started
    # A second wave would cost at least 2 * TIMEOUT_S; the margin below that absorbs
    # starting 75 threads on a slow CI runner (1.14 s was seen against 1.125 s).
    assert elapsed < 1.9 * TIMEOUT_S, elapsed
    assert outcomes == [(n, None) for n in range(75)]


