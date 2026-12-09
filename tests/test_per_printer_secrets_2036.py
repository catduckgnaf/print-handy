"""Per-printer secret names for OctoPrint and stock Flashforge (#2036).

Two printers of one of these families used to read one shared variable, so a
second OctoPrint printer or a second stock AD5X could never hold its own key.
Each roster entry now names its own variables, the shared names stay the
fallback for an entry that names none, and a named variable that is unset
refuses instead of falling back. Everything here goes through the real
settings loader, the real per-printer adapter routing and the real
add-printer entry points; only the network seam is faked.
"""
import io
import json
from types import SimpleNamespace

import pytest
import yaml

from print_handy import settings
from print_handy.bot import guided
from print_handy.printers.flashforge_stock import client as stock_client
from print_handy.printers.flashforge_stock.client import StockLanError
from print_handy.printers.octoprint import client as octo_client
from print_handy.printers.octoprint.client import OctoPrintError
from print_handy.runtime import family_control
from print_handy.setup_wizard import Wizard, build_plan

OCTO_ROSTER = """\
printers:
  - id: ender-a
    name: Ender A
    model: octoprint.ender3
    octoprint_url: http://192.0.2.31
    octoprint_api_key_env: OCTOPRINT_API_KEY_ENDER_A
  - id: ender-b
    name: Ender B
    model: octoprint.ender3
    octoprint_url: http://192.0.2.32
    octoprint_api_key_env: OCTOPRINT_API_KEY_ENDER_B
"""

STOCK_ROSTER = """\
printers:
  - id: stock-a
    name: Stock A
    model: flashforge_stock.ad5x
    host: 192.0.2.21
    serial_env: AD5X_SERIAL_STOCK_A
    check_code_env: AD5X_CHECK_CODE_STOCK_A
  - id: stock-b
    name: Stock B
    model: flashforge_stock.ad5x
    host: 192.0.2.22
    serial_env: AD5X_SERIAL_STOCK_B
    check_code_env: AD5X_CHECK_CODE_STOCK_B
"""

SECRET_NAMES = ("OCTOPRINT_API_KEY", "OCTOPRINT_API_KEY_ENDER_A", "OCTOPRINT_API_KEY_ENDER_B",
                "OCTOPRINT_API_KEY_ENDER_TWO", "AD5X_SERIAL", "AD5X_CHECK_CODE",
                "AD5X_SERIAL_STOCK_A", "AD5X_CHECK_CODE_STOCK_A", "AD5X_SERIAL_STOCK_B",
                "AD5X_CHECK_CODE_STOCK_B", "AD5X_SERIAL_STOCK_TWO", "AD5X_CHECK_CODE_STOCK_TWO")


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    for name in SECRET_NAMES:
        monkeypatch.delenv(name, raising=False)
    yield
    settings.set_override(None)


def _load(tmp_path, text):
    path = tmp_path / "local.yaml"
    path.write_text(text + f"paths:\n  state_home: {tmp_path}/h\n")
    data = settings.load(local=path, environ={})
    settings.set_override(data)
    return data


@pytest.fixture
def octo_wire(monkeypatch):
    """Fake OctoPrint transport: records (host, X-Api-Key) per request."""
    seen = []

    class Reply:
        def __init__(self, body):
            self.body = body

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self):
            return self.body

    def fake_urlopen(request, timeout=None):
        host = request.full_url.split("://", 1)[1].split("/", 1)[0]
        seen.append((host, request.get_header("X-api-key")))
        if request.full_url.endswith("/api/printer"):
            return Reply(json.dumps({"state": {"flags": {"operational": True, "ready": True}}}).encode())
        return Reply(json.dumps({"job": {"file": {}}, "progress": {}}).encode())

    monkeypatch.setattr(octo_client, "urlopen", fake_urlopen)
    return seen


@pytest.fixture
def stock_wire(monkeypatch):
    """Fake stock LAN transport: records (host, serialNumber, checkCode) per POST."""
    seen = []

    def fake_post(url, body, content_type):
        host = url.split("://", 1)[1].split(":", 1)[0]
        seen.append((host, body["serialNumber"], body["checkCode"]))
        return {"code": 0, "detail": {"status": "ready"}}

    monkeypatch.setattr(stock_client, "_urlopen_post", fake_post)
    return seen


@pytest.fixture
def log_stream():
    """The real Print Handy handler on a stream, removed again after the test."""
    import logging

    from print_handy import logs

    root = logging.getLogger()
    before, level = list(root.handlers), root.level
    stream = io.StringIO()

    def start(fmt):
        logs.configure({"format": fmt}, stream=stream)
        return stream
    yield start
    for handler in list(root.handlers):
        if handler not in before:
            root.removeHandler(handler)
            handler.close()
    root.setLevel(level)


def _status(printer_id):
    adapter = family_control.adapter_for(printer_id)
    return family_control.status_fn_for(adapter)()


# ---------------------------------------------------------------------- routing per printer

def test_two_octoprint_printers_each_send_their_own_key(tmp_path, monkeypatch, octo_wire):
    _load(tmp_path, OCTO_ROSTER)
    monkeypatch.setenv("OCTOPRINT_API_KEY_ENDER_A", "key-for-a")
    monkeypatch.setenv("OCTOPRINT_API_KEY_ENDER_B", "key-for-b")
    monkeypatch.setenv("OCTOPRINT_API_KEY", "shared-key")  # never used when an entry names its own
    assert _status("ender-a")["state"] == "standby"
    assert _status("ender-b")["state"] == "standby"
    assert set(octo_wire) == {("192.0.2.31", "key-for-a"), ("192.0.2.32", "key-for-b")}


def test_two_stock_printers_each_send_their_own_serial_and_check_code(tmp_path, monkeypatch, stock_wire):
    _load(tmp_path, STOCK_ROSTER)
    monkeypatch.setenv("AD5X_SERIAL_STOCK_A", "SN-A")
    monkeypatch.setenv("AD5X_CHECK_CODE_STOCK_A", "code-a")
    monkeypatch.setenv("AD5X_SERIAL_STOCK_B", "SN-B")
    monkeypatch.setenv("AD5X_CHECK_CODE_STOCK_B", "code-b")
    monkeypatch.setenv("AD5X_SERIAL", "SN-SHARED")
    monkeypatch.setenv("AD5X_CHECK_CODE", "code-shared")
    _status("stock-a")
    _status("stock-b")
    assert stock_wire == [("192.0.2.21", "SN-A", "code-a"), ("192.0.2.22", "SN-B", "code-b")]


# ---------------------------------------------------------------------- existing installs

def test_single_octoprint_install_with_the_shared_name_loads_unchanged(tmp_path, monkeypatch, octo_wire):
    data = _load(tmp_path, "printer:\n  model: octoprint.ender3\n"
                           "services:\n  octoprint_url: http://192.0.2.40\n")
    assert "octoprint_api_key_env" not in data["services"]  # the legacy view gains no key
    assert settings.printers(data)[0]["octoprint_api_key_env"] == "OCTOPRINT_API_KEY"
    monkeypatch.setenv("OCTOPRINT_API_KEY", "shared-key")
    _status(None)
    assert octo_wire and set(octo_wire) == {("192.0.2.40", "shared-key")}


def test_single_stock_install_with_the_shared_names_loads_unchanged(tmp_path, monkeypatch, stock_wire):
    data = _load(tmp_path, "printer:\n  model: flashforge_stock.ad5x\n"
                           "flashforge_stock:\n  host: 192.0.2.41\n")
    entry = settings.printers(data)[0]
    assert (entry["serial_env"], entry["check_code_env"]) == ("AD5X_SERIAL", "AD5X_CHECK_CODE")
    monkeypatch.setenv("AD5X_SERIAL", "SN-SHARED")
    monkeypatch.setenv("AD5X_CHECK_CODE", "code-shared")
    _status(None)
    assert stock_wire == [("192.0.2.41", "SN-SHARED", "code-shared")]


def test_a_roster_entry_without_a_name_keeps_the_shared_key(tmp_path, monkeypatch, octo_wire):
    _load(tmp_path, OCTO_ROSTER.replace("    octoprint_api_key_env: OCTOPRINT_API_KEY_ENDER_A\n", ""))
    monkeypatch.setenv("OCTOPRINT_API_KEY", "shared-key")
    monkeypatch.setenv("OCTOPRINT_API_KEY_ENDER_B", "key-for-b")
    _status("ender-a")
    _status("ender-b")
    assert set(octo_wire) == {("192.0.2.31", "shared-key"), ("192.0.2.32", "key-for-b")}


def test_a_bad_variable_name_is_refused_at_load(tmp_path):
    with pytest.raises(settings.SettingsError, match="ender-b.*octoprint_api_key_env"):
        _load(tmp_path, OCTO_ROSTER.replace("OCTOPRINT_API_KEY_ENDER_B", "not a name"))


# ---------------------------------------------------------------------- missing secrets

def test_missing_octoprint_key_refuses_naming_printer_and_variable(tmp_path, monkeypatch, octo_wire):
    _load(tmp_path, OCTO_ROSTER)
    monkeypatch.setenv("OCTOPRINT_API_KEY_ENDER_A", "key-for-a")
    monkeypatch.setenv("OCTOPRINT_API_KEY", "shared-key")  # present, and still not used
    with pytest.raises(OctoPrintError) as caught:
        _status("ender-b")
    message = str(caught.value)
    assert "Ender B" in message and "OCTOPRINT_API_KEY_ENDER_B" in message
    assert "shared-key" not in message and "key-for-a" not in message
    assert octo_wire == []  # no silent fallback: nothing was sent
    _status("ender-a")  # the other printer is unaffected
    assert set(octo_wire) == {("192.0.2.31", "key-for-a")}


def test_missing_stock_check_code_refuses_naming_printer_and_variable(tmp_path, monkeypatch, stock_wire):
    _load(tmp_path, STOCK_ROSTER)
    monkeypatch.setenv("AD5X_SERIAL_STOCK_A", "SN-A")
    monkeypatch.setenv("AD5X_CHECK_CODE_STOCK_A", "code-a")
    monkeypatch.setenv("AD5X_SERIAL_STOCK_B", "SN-B")
    monkeypatch.setenv("AD5X_CHECK_CODE", "code-shared")
    with pytest.raises(StockLanError) as caught:
        _status("stock-b")
    message = str(caught.value)
    assert "Stock B" in message and "AD5X_CHECK_CODE_STOCK_B" in message
    for value in ("SN-B", "code-shared", "code-a", "SN-A"):
        assert value not in message
    assert stock_wire == []
    _status("stock-a")
    assert stock_wire == [("192.0.2.21", "SN-A", "code-a")]


# ---------------------------------------------------------------------- log redaction

MIXED_ROSTER = OCTO_ROSTER + """\
  - id: stock-a
    name: Stock A
    model: flashforge_stock.ad5x
    host: 192.0.2.21
    serial_env: AD5X_SERIAL_STOCK_A
    check_code_env: AD5X_CHECK_CODE_STOCK_A
  - id: a1
    model: bambulab.a1
    lan_host: 192.0.2.60
    lan_serial: "00M00A000000000"
    lan_access_code_env: BAMBU_LAN_PASSWORD_A1
  - id: mk4s
    model: prusa.mk4s
    link_host: 192.0.2.70
    api_key_env: PRUSA_LINK_API_KEY_MK4S
"""

ROSTER_SECRETS = {
    "OCTOPRINT_API_KEY_ENDER_B": "octo-value-for-b",
    "AD5X_SERIAL_STOCK_A": "SNSTOCKVALUE01",
    "AD5X_CHECK_CODE_STOCK_A": "checkvalue01",
    "BAMBU_LAN_PASSWORD_A1": "bambuvalue01",
    "PRUSA_LINK_API_KEY_MK4S": "prusavalue01",
}


@pytest.mark.parametrize("fmt", ["text", "json"])
def test_values_of_roster_named_secrets_are_masked_in_logs(tmp_path, monkeypatch, log_stream, fmt):
    # Per-printer names end in the printer id and the stock pair has no
    # secret suffix, so only the roster itself says these are secrets.
    import logging

    for name, value in ROSTER_SECRETS.items():
        monkeypatch.setenv(name, value)
    _load(tmp_path, MIXED_ROSTER)
    stream = log_stream(fmt)
    logger = logging.getLogger("print_handy.printers.octoprint.adapter")
    for value in ROSTER_SECRETS.values():
        logger.warning("printer replied to request with %s", value)
    output = stream.getvalue()
    assert output.count("printer replied") == len(ROSTER_SECRETS)
    for value in ROSTER_SECRETS.values():
        assert value not in output


def test_short_values_of_roster_named_secrets_are_still_masked(tmp_path, monkeypatch, log_stream):
    # #2077: the eight-character floor only guards the suffix guess. A
    # variable the roster names is a secret by declaration, so a short
    # check code is hidden too, while a short suffix match is not.
    import logging

    monkeypatch.setenv("AD5X_CHECK_CODE_STOCK_A", "c0d3x")
    monkeypatch.setenv("PH2077_DEBUG_KEY", "k3yz")
    _load(tmp_path, MIXED_ROSTER)
    stream = log_stream("text")
    logging.getLogger("print_handy.printers.flashforge_stock.client").warning(
        "printer replied with c0d3x and k3yz")
    output = stream.getvalue()
    assert "printer replied" in output
    assert "c0d3x" not in output
    assert "k3yz" in output


# A legacy single-printer config names its own variable in [services] or [flashforge_stock].
# The names end in no secret suffix, so only the loader can say these are secrets.
LEGACY_CUSTOM_NAMES = [
    ("printer:\n  model: octoprint.ender3\n"
     "services:\n  octoprint_url: http://192.0.2.40\n  octoprint_api_key_env: OCTO_LEGACY_CREDENTIAL\n",
     "OCTO_LEGACY_CREDENTIAL", "octolegacyvalue01"),
    ("printer:\n  model: flashforge_stock.ad5x\n"
     "flashforge_stock:\n  host: 192.0.2.41\n  serial_env: STOCK_LEGACY_SERIAL_NO\n",
     "STOCK_LEGACY_SERIAL_NO", "SNLEGACYVALUE01"),
    ("printer:\n  model: flashforge_stock.ad5x\n"
     "flashforge_stock:\n  host: 192.0.2.41\n  check_code_env: STOCK_LEGACY_CODE\n",
     "STOCK_LEGACY_CODE", "legacycode01"),
]


@pytest.mark.parametrize("text, name, value", LEGACY_CUSTOM_NAMES,
                         ids=["octoprint_api_key_env", "serial_env", "check_code_env"])
def test_values_of_legacy_custom_named_secrets_are_masked_in_logs(tmp_path, monkeypatch, log_stream,
                                                                   text, name, value):
    import logging

    from print_handy import logs

    # Start from an empty registry so a name an earlier load registered cannot hide a miss.
    monkeypatch.setattr(logs, "_roster_secret_envs", set())
    monkeypatch.setenv(name, value)
    _load(tmp_path, text)
    stream = log_stream("text")
    logging.getLogger("print_handy.printers.octoprint.adapter").warning("printer replied with %s", value)
    output = stream.getvalue()
    assert "printer replied" in output
    assert value not in output


# ---------------------------------------------------------------------- add-printer flows

def _octo_install(tmp_path):
    """An existing single OctoPrint printer on the shared key, as a roster file."""
    path = tmp_path / "local.yaml"
    path.write_text("printers:\n  - id: ender-one\n    name: Ender One\n    model: octoprint.ender3\n"
                    "    octoprint_url: http://192.0.2.31\n"
                    f"paths:\n  state_home: {tmp_path}/h\n")
    return path


def test_web_ui_add_names_per_printer_variables_and_both_printers_route(tmp_path, monkeypatch, octo_wire):
    from print_handy.webui import printer_handlers

    path = _octo_install(tmp_path)
    environ = {"PRINT_HANDY_CONFIG": str(path)}
    cfg = settings.load(environ=environ)
    redirects, pages = [], []
    handler = SimpleNamespace(server=SimpleNamespace(webui_environ=environ),
                              _walkthrough_data=lambda: cfg,
                              _printers_page=lambda **kwargs: pages.append(kwargs),
                              _redirect=redirects.append)
    printer_handlers.printers_post(handler, {
        "stage": ["apply"], "name": ["Ender Two"], "model": ["octoprint.ender3"],
        "address": ["http://192.0.2.32"], "routing": ["shared"]})
    assert not pages and redirects, pages
    assert "OCTOPRINT_API_KEY_ENDER_TWO" in redirects[0]
    written = yaml.safe_load(path.read_text())["printers"]
    assert written[1]["octoprint_api_key_env"] == "OCTOPRINT_API_KEY_ENDER_TWO"
    assert "octoprint_api_key_env" not in written[0]  # the existing printer keeps the shared name

    settings.set_override(settings.load(local=path, environ={}))
    monkeypatch.setenv("OCTOPRINT_API_KEY", "shared-key")
    monkeypatch.setenv("OCTOPRINT_API_KEY_ENDER_TWO", "key-for-two")
    _status("ender-one")
    _status("ender-two")
    assert set(octo_wire) == {("192.0.2.31", "shared-key"), ("192.0.2.32", "key-for-two")}
    assert "key-for-two" not in path.read_text() and "shared-key" not in path.read_text()


def test_web_ui_add_names_both_stock_variables():
    from print_handy.webui import printers_page

    entry, error = printers_page.build_entry(
        {"name": ["Stock Two"], "model": ["flashforge_stock.ad5x"], "address": ["192.0.2.22"]}, [])
    assert error is None
    assert (entry["serial_env"], entry["check_code_env"]) == ("AD5X_SERIAL_STOCK_TWO",
                                                              "AD5X_CHECK_CODE_STOCK_TWO")


def _chat_store(tmp_path):
    return guided.SetupStore(tmp_path / "guided-setup.json")


def _say(store, text, **kwargs):
    kwargs.setdefault("report", lambda: "REPORT")
    kwargs.setdefault("now", 10_000)
    return guided.handle_text("k", text, store=store, **kwargs)


def test_chat_add_writes_the_per_printer_name_and_never_a_value(tmp_path, monkeypatch):
    path = _octo_install(tmp_path)
    monkeypatch.setenv("PRINT_HANDY_CONFIG", str(path))
    monkeypatch.delenv("PRINT_HANDY_USER_CONFIG", raising=False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))  # no operator file of the runner's
    st = _chat_store(tmp_path)
    ok = lambda answers: guided.ProbeOutcome(True, "the printer answered")  # noqa: E731
    loader = lambda: settings.load(local=path, environ={})  # noqa: E731
    _say(st, "/print-handy add-printer", config_loader=loader)
    for answer in ("octoprint.ender3", "Ender Two", "http://192.0.2.32"):
        reply = _say(st, answer, probe_runner=ok)
    assert "$OCTOPRINT_API_KEY_ENDER_TWO" in reply and "shared" not in reply
    _say(st, "stored", probe_runner=ok)
    review = _say(st, "test", probe_runner=ok)
    assert "`$OCTOPRINT_API_KEY_ENDER_TWO`" in review
    done = _say(st, "apply shared")
    assert "Printer onboarding complete" in done, done
    written = yaml.safe_load(path.read_text())["printers"]
    assert [row["id"] for row in written] == ["ender-one", "ender-two"]
    assert written[1]["octoprint_api_key_env"] == "OCTOPRINT_API_KEY_ENDER_TWO"
    assert "octoprint_api_key_env" not in written[0]
    resolved = settings.by_id("ender-two", settings.load(local=path, environ={}))
    assert resolved["octoprint_api_key_env"] == "OCTOPRINT_API_KEY_ENDER_TWO"


def test_chat_probe_reads_the_per_printer_stock_names(monkeypatch):
    from print_handy.runtime import _config

    asked = []
    monkeypatch.setattr(_config, "profile_env_value", lambda name: asked.append(name) or "")
    outcome = guided._default_onboard_probe({"model": "flashforge_stock.ad5x", "printer_id": "stock-two",
                                             "name": "Stock Two", "host": "192.0.2.22"})
    assert asked == ["AD5X_SERIAL_STOCK_TWO", "AD5X_CHECK_CODE_STOCK_TWO"]
    assert not outcome.ok
    assert "AD5X_SERIAL_STOCK_TWO and AD5X_CHECK_CODE_STOCK_TWO" in outcome.text


def test_setup_wizard_gives_two_stock_printers_their_own_pair(tmp_path):
    answers = {
        "brand": "flashforge_stock", "model": "flashforge_stock.ad5x",
        "stock_host": "192.0.2.21", "stock_serial": "SNA0001", "stock_check_code": "code-a",
        "spoolman": "skip", "camera": "no", "have_bot": "yes", "discord_chat_id": "100000000000000001",
        "discord_bot_token": "tok",
        "add_printer_2": "yes", "printer1_id": "stock-a", "printer1_chat_id": "",
        "p2_brand": "flashforge_stock", "p2_model": "flashforge_stock.ad5x",
        "p2_stock_host": "192.0.2.22", "p2_stock_serial": "SNB0002", "p2_stock_check_code": "code-b",
        "p2_id": "stock-b", "p2_chat_id": "100000000000000003", "p2_camera": "no",
        "add_printer_3": "no",
    }
    plan = build_plan(Wizard(answers=answers, input_stream=io.StringIO(""), output=io.StringIO()))
    first, second = plan["config"]["printers"]
    assert (first["serial_env"], first["check_code_env"]) == ("AD5X_SERIAL_STOCK_A", "AD5X_CHECK_CODE_STOCK_A")
    assert (second["serial_env"], second["check_code_env"]) == ("AD5X_SERIAL_STOCK_B", "AD5X_CHECK_CODE_STOCK_B")
    assert plan["secrets"]["AD5X_CHECK_CODE_STOCK_A"] == "code-a"
    assert plan["secrets"]["AD5X_CHECK_CODE_STOCK_B"] == "code-b"
    assert "AD5X_CHECK_CODE" not in plan["secrets"]
    dumped = yaml.safe_dump(plan["config"])
    assert "code-a" not in dumped and "code-b" not in dumped
    local = tmp_path / "local.yaml"
    local.write_text(dumped)
    data = settings.load(local=local, environ={})
    assert settings.by_id("stock-b", data)["check_code_env"] == "AD5X_CHECK_CODE_STOCK_B"


def test_setup_wizard_gives_two_octoprint_printers_their_own_key():
    answers = {
        "brand": "octoprint", "model": "octoprint.ender3", "has_printer_software": "yes",
        "octoprint_url": "http://192.0.2.31", "octoprint_api_key": "key-a",
        "spoolman": "skip", "camera": "no", "have_bot": "yes", "discord_chat_id": "100000000000000001",
        "discord_bot_token": "tok",
        "add_printer_2": "yes", "printer1_id": "ender-a", "printer1_chat_id": "",
        "p2_brand": "octoprint", "p2_model": "octoprint.ender3", "p2_has_printer_software": "yes",
        "p2_octoprint_url": "http://192.0.2.32", "p2_octoprint_api_key": "key-b",
        "p2_id": "ender-b", "p2_chat_id": "100000000000000003", "p2_camera": "no",
        "add_printer_3": "no",
    }
    plan = build_plan(Wizard(answers=answers, input_stream=io.StringIO(""), output=io.StringIO()))
    first, second = plan["config"]["printers"]
    assert first["octoprint_api_key_env"] == "OCTOPRINT_API_KEY_ENDER_A"
    assert second["octoprint_api_key_env"] == "OCTOPRINT_API_KEY_ENDER_B"
    assert plan["secrets"]["OCTOPRINT_API_KEY_ENDER_A"] == "key-a"
    assert plan["secrets"]["OCTOPRINT_API_KEY_ENDER_B"] == "key-b"
    assert "OCTOPRINT_API_KEY" not in plan["secrets"]
    assert not any("differs from an earlier printer" in note for note in plan["notes"])
