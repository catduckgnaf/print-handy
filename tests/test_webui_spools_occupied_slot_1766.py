"""#1766: no load or swap control on the Spools page defaults to an occupied
slot, and loading over a loaded spool names that spool and asks to confirm.

Driven through the real server (GET and POST /spools/<id>) with the real
spools view on the fake Spoolman from test_webui_spools.py, where slot 2
holds spool 3; nothing reaches a printer.
"""
import http.client
import re
import tempfile
import threading
import unittest
import urllib.parse
from unittest import mock

from print_handy.runtime import spool_sync
from print_handy.webui import server, spools

from tests.test_webui_spools import (PRINTER, TOKEN, FakeSpoolman, fake_mr, load_settings,
                                     signed_in, state_file)

OCCUPIED = {"2"}
SLOT_PICKERS = ("slot", "slot_a", "slot_b")


def forms(raw, action):
    """Every form on the page that posts the given spool_action."""
    return [form for form in re.findall(r"<form .*?</form>", raw, re.S)
            if f'name="spool_action" value="{action}"' in form]


def options(form, name):
    """[(attributes, label)] of the named select's options in one form."""
    match = re.search(rf'<select name="{name}"[^>]*>(.*?)</select>', form, re.S)
    return re.findall(r"<option([^>]*)>(.*?)</option>", match.group(1), re.S) if match else []


def value(attrs):
    return re.search(r'value="([^"]*)"', attrs).group(1)


def confirm(attrs):
    match = re.search(r'data-confirm="([^"]*)"', attrs)
    return match.group(1) if match else None


def initially_selected(opts):
    """The option a browser shows before anything is picked."""
    for attrs, _label in opts:
        if re.search(r"\bselected\b", attrs):
            return value(attrs)
    return value(opts[0][0])


class OccupiedSlotTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        tmp = self._tmp.name
        for patch in (mock.patch.object(spool_sync, "push_screen", lambda *a, **k: "pushed"),
                      mock.patch.object(spool_sync, "_printer_adapter", lambda pid: None)):
            patch.start()
            self.addCleanup(patch.stop)
        self.fake = FakeSpoolman()
        self.state = state_file(tmp)
        environ = {"WEBUI_ACCESS_TOKEN": TOKEN}
        self.data = load_settings(tmp, "webui:\n  enabled: true\n  port: 8765\n"
                                       "  controls_enabled: true\n", environ=environ)
        deps = {"client": self.fake, "mr": fake_mr(), "state_path": self.state}
        self.httpd = server.make_server(
            self.data, environ=environ, port=0, snapshot_func=lambda: {},
            spools_view_func=lambda pid: spools.spools_view(
                self.data, pid, client=self.fake, state_path=self.state),
            spools_action_func=lambda pid, action, body: spools.spool_action(
                self.data, pid, action, body, **deps))
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.addCleanup(self.httpd.server_close)
        self.addCleanup(self.httpd.shutdown)
        self.port = self.httpd.server_address[1]

    def _request(self, method, path, body=b"", headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            conn.request(method, path, body=body, headers=headers or {})
            response = conn.getresponse()
            return response.status, response.read().decode()
        finally:
            conn.close()

    def page(self):
        code, raw = self._request("GET", f"/spools/{PRINTER}",
                                  headers={server.TOKEN_HEADER: TOKEN})
        self.assertEqual(code, 200, raw)
        return raw

    def test_no_load_or_swap_picker_starts_on_an_occupied_slot(self):
        raw = self.page()
        checked = 0
        for action in ("assign", "swap", "add"):
            for form in forms(raw, action):
                for name in SLOT_PICKERS:
                    opts = options(form, name)
                    if not opts:
                        continue
                    checked += 1
                    with self.subTest(action=action, picker=name):
                        self.assertNotIn(initially_selected(opts), OCCUPIED)
        self.assertGreaterEqual(checked, 4)  # card Load, Assign, both Swap pickers, Add
        swap = forms(raw, "swap")[0]
        self.assertIn('<select name="slot_a" required>', swap)
        self.assertEqual(initially_selected(options(swap, "slot_a")), "")

    def test_swap_with_no_first_slot_picked_is_a_named_refusal(self):
        cookie, csrf = signed_in(self.httpd)
        form = urllib.parse.urlencode({"_csrf": csrf, "spool_action": "swap",
                                       "slot_a": "", "slot_b": "1"}).encode()
        code, raw = self._request(
            "POST", f"/spools/{PRINTER}", form,
            headers={"Content-Type": "application/x-www-form-urlencoded", "Cookie": cookie})
        self.assertEqual(code, 400, raw)
        self.assertIn("slot_a must be a number. Nothing changed.", raw)
        self.assertEqual(self.fake.patches("spool", 3), [])

    def test_loading_over_a_loaded_spool_names_it_and_asks_to_confirm(self):
        raw = self.page()
        card = re.search(r'<article class="sp-card" id="slot-2">.*?</article>', raw, re.S).group(0)
        replace = [f for f in forms(card, "assign") if 'name="spool_id"' in f][0]
        named = confirm(re.search(r"<form([^>]*)>", replace).group(1))
        self.assertRegex(named, r"^Replace .*Pink.* in slot 2\?$")

        add_opts = options(forms(raw, "add")[0], "slot")
        self.assertEqual(initially_selected(add_opts), "")  # the shelf
        by_value = {value(attrs): (attrs, label) for attrs, label in add_opts if value(attrs)}
        self.assertEqual(sorted(by_value), ["1", "2", "3", "4"])
        attrs, label = by_value["2"]
        self.assertEqual(confirm(attrs), named)
        self.assertTrue(label.startswith("Slot 2: ") and "Pink" in label, label)
        for empty in ("1", "3", "4"):
            self.assertIsNone(confirm(by_value[empty][0]), empty)
            self.assertEqual(by_value[empty][1], f"Slot {empty}")
        # The shell's one submit script asks a picked option's confirm.
        self.assertIn("option[data-confirm]:checked", raw)
        self.assertIn("o.dataset.confirm", raw)


if __name__ == "__main__":
    unittest.main()
