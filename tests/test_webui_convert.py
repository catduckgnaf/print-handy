"""Simple conversion (#1986): one file in, a download out, no print unless confirmed.

The slicer and the printer start are replaced. Nothing here launches a
slicer or talks to a printer.
"""
import http.client
import io
import re
import tempfile
import threading
import unittest
import zipfile
from pathlib import Path
from unittest import mock
from urllib.parse import urlencode

from print_handy import settings
from print_handy.webui import convert, server, upload


TOKEN = "convert-route-token"
GCODE = (
    "; estimated printing time (normal mode) = 1h 2m\n"
    "; total filament used [g] = 12.5\n"
    "G1 X1 Y1\n"
)


def _settings(tmp):
    local = Path(tmp) / "local.yaml"
    local.write_text(
        f"paths:\n  state_home: {tmp}/hermes\n"
        "webui:\n  enabled: true\n  port: 8765\n"
        "printers:\n"
        "  - id: bench\n"
        "    name: Bench\n"
        "    model: flashforge.ad5x\n")
    return settings.load(local=local, environ={"WEBUI_ACCESS_TOKEN": TOKEN})


def _state(_printer_id=None):
    return {
        "filament_slots": {"1": {"slot": 1, "material": "PLA"}},
        "spool": {"material": "PLA"},
        "nozzle": {"diameter_mm": 0.4},
        "bed_mm": [220, 220],
    }


def _multipart(fields, filename, content):
    boundary = "----ph-convert"
    chunks = []
    for name, value in fields.items():
        chunks.append((
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="{name}"\r\n\r\n'
            f"{value}\r\n").encode())
    chunks.append((
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'
        "Content-Type: application/octet-stream\r\n\r\n").encode()
        + content + b"\r\n")
    chunks.append(f"--{boundary}--\r\n".encode())
    return b"".join(chunks), f"multipart/form-data; boundary={boundary}"


def _zip_3mf():
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as handle:
        handle.writestr("3D/3dmodel.model", "<model/>")
    return buffer.getvalue()


class ConvertRouteTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.data = _settings(self.tmp)
        self.httpd = server.make_server(
            self.data, environ={"WEBUI_ACCESS_TOKEN": TOKEN}, port=0,
            snapshot_func=lambda: {})
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.httpd.shutdown)
        self.addCleanup(self.httpd.server_close)
        self.port = self.httpd.server_address[1]
        self.calls = []

        def slice_model(source, folder, state, *, preserve_layout, edits, filament_slot):
            self.calls.append({
                "name": Path(source).name,
                "preserve_layout": preserve_layout,
                "edits": edits,
                "slot": filament_slot,
                "state": state,
            })
            folder = Path(folder)
            folder.mkdir(parents=True, exist_ok=True)
            first = folder / "plate_1.gcode"
            first.write_text(GCODE)
            (folder / "plate_1.png").write_bytes(b"\x89PNG\r\n")
            if Path(source).suffix.lower() == ".3mf":
                (folder / "plate_2.gcode").write_text(GCODE)
            return first, {
                "author_notes": ["bed shape replaced with the printer's bed"],
                "project_settings_rewritten": ["printable_area"],
            }, []

        self.slice_patch = mock.patch.object(convert, "run_slice", slice_model)
        self.state_patch = mock.patch.object(convert, "load_printer_state", _state)
        self.send_patch = mock.patch.object(convert, "send_to_printer")
        self.slice_patch.start()
        self.state_patch.start()
        self.send = self.send_patch.start()
        self.addCleanup(self.slice_patch.stop)
        self.addCleanup(self.state_patch.stop)
        self.addCleanup(self.send_patch.stop)

    def request(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
        try:
            conn.request(method, path, body=body, headers=headers or {})
            response = conn.getresponse()
            return response.status, dict(response.getheaders()), response.read()
        finally:
            conn.close()

    def session(self):
        code, headers, _body = self.request(
            "POST", "/login", urlencode({"token": TOKEN}),
            {"Content-Type": "application/x-www-form-urlencoded"})
        self.assertEqual(code, 303)
        cookie = headers["Set-Cookie"].split(";", 1)[0]
        code, _headers, raw = self.request("GET", "/convert", headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        match = re.search(r'name="_csrf" value="([^"]+)"', raw.decode())
        self.assertIsNotNone(match)
        return cookie, match.group(1), raw.decode()

    def _post_file(self, cookie, csrf, filename, content, **fields):
        body, content_type = _multipart(
            {"_csrf": csrf, "printer": "bench", **fields}, filename, content)
        return self.request(
            "POST", "/convert", body,
            {"Cookie": cookie, "Content-Type": content_type})

    def _result(self, cookie, status, headers):
        self.assertEqual(status, 303)
        location = headers["Location"]
        self.assertTrue(location.startswith("/convert?id="))
        code, _headers, raw = self.request("GET", location, headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        return location, raw.decode()

    def test_an_stl_downloads_in_one_submit_without_a_workflow_or_a_send(self):
        cookie, csrf, page = self.session()
        self.assertIn("Convert a model", page)
        self.assertIn("Bench", page)
        code, headers, _body = self._post_file(cookie, csrf, "clip.stl", b"solid clip\n")
        location, result = self._result(cookie, code, headers)
        self.assertEqual(self.calls[0]["preserve_layout"], False)
        self.assertIsNone(self.calls[0]["edits"])
        self.assertIn("1h 2m", result)
        self.assertIn("12.5 g", result)
        self.assertIn("Estimated cost", result)
        self.assertIn("Plates", result)
        self.assertIn('alt="Preview of plate 1"', result)
        self.assertNotIn("Start workflow", result)
        self.assertNotIn('action="/chat"', result)
        self.assertNotIn('action="/workflow"', result)
        self.send.assert_not_called()
        self.assertEqual([row[0] for row in upload.list_inbox(self.data)], ["clip.stl"])
        conversion_id = location.split("id=", 1)[1]
        status, file_headers, payload = self.request(
            "GET", f"/convert/file/{conversion_id}/0", headers={"Cookie": cookie})
        self.assertEqual(status, 200)
        self.assertIn(b"G1 X1", payload)
        self.assertIn("plate_1.gcode", file_headers.get("Content-Disposition", ""))

    def test_a_3mf_keeps_its_layout_and_lists_overrides(self):
        cookie, csrf, _page = self.session()
        code, headers, _body = self._post_file(
            cookie, csrf, "plate.3mf", _zip_3mf(), quality="fine", material="PLA")
        _location, result = self._result(cookie, code, headers)
        self.assertEqual(self.calls[0]["preserve_layout"], True)
        self.assertEqual(self.calls[0]["edits"], {"layer_height": 0.12})
        self.assertEqual(self.calls[0]["slot"], 1)
        self.assertIn("0.12 mm (fine)", result)
        self.assertIn("PLA", result)
        self.assertIn("bed shape replaced", result)
        self.assertIn("printable_area", result)
        self.assertIn("all.zip", result)
        self.assertIn("Download plate 2", result)

    def test_a_missing_material_or_a_bad_file_or_a_bed_miss_names_the_workflow(self):
        cookie, csrf, _page = self.session()
        code, headers, _body = self._post_file(
            cookie, csrf, "clip.stl", b"solid clip\n", material="PETG")
        _location, result = self._result(cookie, code, headers)
        self.assertEqual(self.calls, [])
        self.assertIn("is not loaded", result)
        self.assertIn('href="/workflow"', result)
        self.send.assert_not_called()

        code, headers, _body = self._post_file(cookie, csrf, "notes.stl", b"nope")
        _location, result = self._result(cookie, code, headers)
        self.assertEqual(self.calls, [])
        self.assertIn("cannot be read", result)
        self.assertIn('href="/workflow"', result)

        def refuse(*_args, **_kwargs):
            raise RuntimeError(
                "the model is 300 x 300 mm, larger than the 220 x 220 mm bed")

        with mock.patch.object(convert, "run_slice", refuse):
            code, headers, _body = self._post_file(cookie, csrf, "big.stl", b"solid big\n")
        _location, result = self._result(cookie, code, headers)
        self.assertIn("does not fit the bed", result)
        self.assertIn('href="/workflow"', result)
        self.assertNotIn("/home/", result)
        self.send.assert_not_called()

    def test_send_does_nothing_until_both_boxes_are_ticked(self):
        cookie, csrf, _page = self.session()
        code, headers, _body = self._post_file(cookie, csrf, "clip.stl", b"solid clip\n")
        location, result = self._result(cookie, code, headers)
        match = re.search(r'name="_csrf" value="([^"]+)"', result)
        self.assertIsNotNone(match)
        csrf = match.group(1)
        conversion_id = location.split("id=", 1)[1]

        def post(**fields):
            return self.request(
                "POST", "/convert/send",
                urlencode({"_csrf": csrf, "id": conversion_id, **fields}),
                {"Cookie": cookie, "Content-Type": "application/x-www-form-urlencoded"})

        code, _headers, raw = post()
        self.assertEqual(code, 200)
        self.assertIn("Nothing was sent", raw.decode())
        self.send.assert_not_called()

        code, _headers, raw = post(confirm="yes")
        self.assertEqual(code, 200)
        self.assertIn("bed is clear", raw.decode())
        self.send.assert_not_called()

        code, _headers, raw = post(confirm="yes", bed_clear="yes")
        self.assertEqual(code, 200)
        self.assertIn("Sent.", raw.decode())
        self.send.assert_called_once()
        sent_path, sent_kwargs = self.send.call_args[0][0], self.send.call_args[1]
        self.assertTrue(str(sent_path).endswith("plate_1.gcode"))
        self.assertEqual(sent_kwargs, {"bed_clear": True})

        self.send.side_effect = SystemExit("REFUSED: the printer is busy")
        code, _headers, raw = post(confirm="yes", bed_clear="yes")
        page = raw.decode()
        self.assertIn("was not started", page)
        self.assertIn("printer is busy", page)
        self.assertNotIn("Sent.", page)


class ConvertHelperTests(unittest.TestCase):
    def test_material_match_prefers_an_exact_loaded_slot(self):
        state = {"filament_slots": {
            "2": {"material": "PLA Silk"},
            "1": {"material": "PLA"},
        }}
        problem, chosen = convert.match_material(state, "pla")
        self.assertIsNone(problem)
        self.assertEqual(chosen, (1, "PLA"))
        problem, _chosen = convert.match_material(state, "PETG")
        self.assertEqual(problem, "missing")
        self.assertEqual(convert.match_material(state, ""), (None, None))

    def test_a_bed_failure_is_not_called_a_slicer_crash(self):
        kind, sentence = convert.classify_failure(
            RuntimeError("does not fit the 235 mm bed"))
        self.assertEqual(kind, "fit")
        self.assertIn("does not fit the bed", sentence)
