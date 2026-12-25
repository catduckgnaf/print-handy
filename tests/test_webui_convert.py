"""Simple conversion (#1986): one file in, a download out, no print unless confirmed.

The slicer and the printer start are replaced. Nothing here launches a
slicer or talks to a printer.
"""
import http.client
import io
import re
import shutil
import tempfile
import threading
import unittest
import zipfile
from pathlib import Path
from unittest import mock
from urllib.parse import urlencode

from print_handy import settings
from print_handy.core import start_truth
from print_handy.gcode.artifact import file_sha256
from print_handy.launch import print_now as launch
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
        "    model: flashforge.ad5x\n"
        "  - id: spare\n"
        "    name: Spare\n"
        "    model: flashforge.ad5m\n")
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


def _zip_3mf(*plates):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as handle:
        handle.writestr("3D/3dmodel.model", "<model/>")
        for plate in plates:
            handle.writestr(f"Metadata/plate_{plate}.png", b"preview")
    return buffer.getvalue()


class ConvertRouteTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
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

        def slice_model(source, folder, state, *, preserve_layout, edits, filament_slot, adapter=None):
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
            return first, {
                "author_notes": ["bed shape replaced with the printer's bed"],
                "project_settings_rewritten": ["printable_area"],
            }, []

        self.real_slice = convert.run_slice
        self.real_send = convert.send_to_printer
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
        self.assertNotIn("Estimated cost", result)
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
        self.assertIn("Download plate 1", result)

    def test_secondary_output_is_not_advertised_as_print_ready(self):
        cookie, csrf, _page = self.session()

        def fake_slice(source, folder, state, **kwargs):
            folder.mkdir(parents=True)
            plate = folder / "plate_1.gcode"
            plate.write_text(GCODE)
            (folder / "plate_2.gcode").write_text(GCODE)
            return plate, {}, []

        with mock.patch.object(convert, "run_slice", side_effect=fake_slice):
            code, headers, _ = self._post_file(cookie, csrf, "plates.3mf", _zip_3mf())
        location, page = self._result(cookie, code, headers)
        self.assertTrue("more than one plate" in page)
        self.assertNotIn("Download plate", page)
        self.assertNotIn('action="/convert/send"', page)
        self.assertIn('<a href="/chat">Print it from Chat</a>', page)
        conversion_id = location.split("id=", 1)[1]
        status, _, _ = self.request(
            "GET", f"/convert/file/{conversion_id}/all.zip", headers={"Cookie": cookie})
        self.assertEqual(status, 404)

    def test_uninspectable_3mf_returns_a_saved_failure_with_workflow(self):
        cookie, csrf, _page = self.session()
        with mock.patch("print_handy.core.orca_adapter._source_plate_count",
                        side_effect=NotImplementedError("unsupported ZIP compression")):
            code, headers, _ = self._post_file(cookie, csrf, "broken.3mf", _zip_3mf())
        location, page = self._result(cookie, code, headers)
        self.assertIn("cannot be read", page)
        self.assertIn('<a href="/chat">Print it from Chat</a>', page)
        self.assertFalse(self.calls)
        self.send.assert_not_called()
        record = convert.load_record(self.data, location.split("id=", 1)[1])
        self.assertEqual(record["status"], "failed")
        self.assertEqual(record["error_kind"], "read")

    def test_declared_multi_plate_source_goes_to_the_workflow(self):
        cookie, csrf, _page = self.session()
        code, headers, _ = self._post_file(cookie, csrf, "plates.3mf", _zip_3mf(1, 2))
        _, page = self._result(cookie, code, headers)
        self.assertTrue("more than one plate" in page)
        self.assertIn('<a href="/chat">Print it from Chat</a>', page)
        self.assertFalse(self.calls)
        self.send.assert_not_called()

    def test_a_missing_material_or_a_bad_file_or_a_bed_miss_names_the_workflow(self):
        cookie, csrf, _page = self.session()
        code, headers, _body = self._post_file(
            cookie, csrf, "clip.stl", b"solid clip\n", material="PETG")
        _location, result = self._result(cookie, code, headers)
        self.assertEqual(self.calls, [])
        self.assertIn("is not loaded", result)
        self.assertIn('<a href="/chat">Print it from Chat</a>', result)
        self.send.assert_not_called()

        code, headers, _body = self._post_file(cookie, csrf, "notes.stl", b"nope")
        _location, result = self._result(cookie, code, headers)
        self.assertEqual(self.calls, [])
        self.assertIn("cannot be read", result)
        self.assertIn('<a href="/chat">Print it from Chat</a>', result)

        def refuse(*_args, **_kwargs):
            raise RuntimeError(
                "the model is 300 x 300 mm, larger than the 220 x 220 mm bed")

        with mock.patch.object(convert, "run_slice", refuse):
            code, headers, _body = self._post_file(cookie, csrf, "big.stl", b"solid big\n")
        _location, result = self._result(cookie, code, headers)
        self.assertIn("does not fit the bed", result)
        self.assertIn('<a href="/chat">Print it from Chat</a>', result)
        self.assertNotIn("/home/", result)
        self.send.assert_not_called()

    def test_selected_printer_owns_the_slice_and_confirmed_launch(self):
        from print_handy.core import orca_adapter

        def fake_slice(source, folder, state, **kwargs):
            folder.mkdir(parents=True)
            plate = folder / "plate_1.gcode"
            plate.write_text(GCODE)
            return plate, {}, []

        cookie, csrf, _page = self.session()
        with mock.patch.object(convert, "run_slice", wraps=self.real_slice), \
             mock.patch.object(orca_adapter, "slice_model", side_effect=fake_slice) as slicer:
            code, headers, _ = self._post_file(cookie, csrf, "clip.stl", b"solid clip\n", printer="spare")
        location, page = self._result(cookie, code, headers)
        match = re.search(r'name="_csrf" value="([^"]+)"', page)
        assert match is not None
        token = match.group(1)
        conversion_id = location.split("id=", 1)[1]
        with mock.patch.object(convert, "send_to_printer", wraps=self.real_send), \
             mock.patch.object(launch, "_print_now_control_lock") as lock, \
             mock.patch.object(launch, "_record_intake_receipt_started"), \
             mock.patch.object(launch, "_print_now_locked", return_value={"started": True}) as start:
            code, _, raw = self.request(
                "POST", "/convert/send",
                urlencode({"_csrf": token, "id": conversion_id, "confirm": "yes", "bed_clear": "yes"}),
                {"Cookie": cookie, "Content-Type": "application/x-www-form-urlencoded"})
        self.assertEqual(code, 303)
        self.assertIn(b"print was started", self.request("GET", f"/convert?id={conversion_id}", headers={"Cookie": cookie})[2])
        target = lock.call_args.args[0]
        with self.subTest(stage="slice"):
            self.assertEqual(getattr(slicer.call_args.kwargs.get("adapter"), "key", None), "flashforge.ad5m")
        with self.subTest(stage="launch"):
            self.assertEqual(target.printer_id, "spare")
            self.assertEqual(target.job["printer_model"], "flashforge.ad5m")
        self.assertEqual(target.gcode, convert.convert_root(self.data) / conversion_id / "sliced" / "plate_1.gcode")
        self.assertEqual(start.call_args.kwargs["locked_printer_id"], "spare")
        self.assertEqual(target.sha, file_sha256(target.gcode))

    def test_real_handler_lock_and_transport_outcomes(self):
        """Selected printer and exact plate reach the real lock before transport."""
        from types import SimpleNamespace
        from print_handy.core import control_lock

        cookie, csrf, _ = self.session()
        real_lock = launch._print_now_control_lock
        for phase, started, expected, outcome in (
            (start_truth.PHASE_PREPARING, True, "preparing to print", "preparing"),
            (start_truth.PHASE_UNRESOLVED, False, "could not confirm a start", "unconfirmed"),
            (start_truth.PHASE_EXECUTING, True, "print was started", "started"),
        ):
            with self.subTest(phase=phase):
                code, headers, _ = self._post_file(cookie, csrf, "clip.stl", b"solid clip\n", printer="spare")
                location, page = self._result(cookie, code, headers)
                token = re.search(r'name="_csrf" value="([^"]+)"', page).group(1)
                conversion_id = location.split("id=", 1)[1]
                plate = convert.convert_root(self.data) / conversion_id / "sliced" / "plate_1.gcode"
                seen = []

                def lock_spy(target, *, seen=seen):
                    seen.append((target.printer_id, target.gcode, target.sha))
                    return real_lock(target)

                def transport(adapter, state, gcode, job, job_path, wait_s, reprint,
                              *, plate=plate, started=started, phase=phase):
                    self.assertTrue(control_lock.control_lock("spare").locked())
                    self.assertEqual(job["printer_id"], "spare")
                    self.assertEqual(gcode, plate)
                    return {"started": started, "phase": phase}

                with mock.patch.object(settings, "_override", self.data), \
                     mock.patch.object(convert, "send_to_printer", wraps=self.real_send), \
                     mock.patch.object(launch, "_print_now_control_lock", side_effect=lock_spy), \
                     mock.patch.object(launch.printers, "get", return_value=SimpleNamespace(transport="flashforge_stock")), \
                     mock.patch.object(launch.printer_state, "load", return_value={}), \
                     mock.patch.object(launch, "_print_flashforge_stock", side_effect=transport) as dispatched, \
                     mock.patch.object(launch, "_record_intake_receipt_started"):
                    code, _, page = self._send(cookie, token, conversion_id, confirm="yes", bed_clear="yes")
                self.assertEqual(code, 303)
                self.assertEqual(seen, [("spare", plate, file_sha256(plate))])
                dispatched.assert_called_once()
                self.assertIn(expected, page)
                self.assertEqual(convert.load_record(self.data, conversion_id)["send"]["outcome"], outcome)
                if outcome != "started":
                    self.assertNotIn("print was started", page)

    def test_changed_output_is_not_sent(self):
        cookie, csrf, _page = self.session()
        status, headers, _ = self._post_file(cookie, csrf, "clip.stl", b"solid clip\n")
        location, page = self._result(cookie, status, headers)
        match = re.search(r'name="_csrf" value="([^"]+)"', page)
        assert match is not None
        conversion_id = location.split("id=", 1)[1]
        plate = convert.convert_root(self.data) / conversion_id / "sliced" / "plate_1.gcode"
        plate.write_text(GCODE.replace("X1", "X2"))
        status, _, raw = self.request(
            "POST", "/convert/send",
            urlencode({"_csrf": match.group(1), "id": conversion_id, "confirm": "yes", "bed_clear": "yes"}),
            {"Cookie": cookie, "Content-Type": "application/x-www-form-urlencoded"})
        self.assertEqual(status, 200)
        self.assertTrue(b"Nothing was sent" in raw)
        self.send.assert_not_called()
        status, _, _ = self.request("GET", f"/convert/file/{conversion_id}/0", headers={"Cookie": cookie})
        self.assertEqual(status, 404)

    def test_missing_or_empty_slicer_output_is_not_ready(self):
        cookie, csrf, _page = self.session()
        for empty in (False, True):
            with self.subTest(empty=empty):
                def fake_slice(source, folder, state, *, empty=empty, **kwargs):
                    folder.mkdir(parents=True)
                    plate = folder / "plate_1.gcode"
                    if empty:
                        plate.touch()
                    return plate, {}, []

                with mock.patch.object(convert, "run_slice", side_effect=fake_slice):
                    code, headers, _ = self._post_file(cookie, csrf, "clip.stl", b"solid clip\n")
                _, page = self._result(cookie, code, headers)
                self.assertIn("finished without a print file", page)
                self.assertNotIn("Download plate", page)
                self.assertNotIn('action="/convert/send"', page)

    def _ready_conversion(self, cookie, csrf):
        code, headers, _ = self._post_file(cookie, csrf, "clip.stl", b"solid clip\n")
        location, result = self._result(cookie, code, headers)
        match = re.search(r'name="_csrf" value="([^"]+)"', result)
        self.assertIsNotNone(match)
        return match.group(1), location.split("id=", 1)[1]

    def _send(self, cookie, csrf, conversion_id, **fields):
        """POST /convert/send; returns the status, the Location header and the page after any redirect."""
        code, headers, raw = self.request(
            "POST", "/convert/send",
            urlencode({"_csrf": csrf, "id": conversion_id, **fields}),
            {"Cookie": cookie, "Content-Type": "application/x-www-form-urlencoded"})
        location = headers.get("Location")
        if code == 303:
            _, _, raw = self.request("GET", location, headers={"Cookie": cookie})
        return code, location, raw.decode()

    def test_send_does_nothing_until_both_boxes_are_ticked(self):
        cookie, csrf, _page = self.session()
        csrf, conversion_id = self._ready_conversion(cookie, csrf)

        code, _location, page = self._send(cookie, csrf, conversion_id)
        self.assertEqual(code, 200)
        self.assertIn("Nothing was sent", page)
        self.send.assert_not_called()

        code, _location, page = self._send(cookie, csrf, conversion_id, confirm="yes")
        self.assertEqual(code, 200)
        self.assertIn("bed is clear", page)
        self.send.assert_not_called()

        self.send.return_value = {"started": True, "phase": start_truth.PHASE_EXECUTING}
        code, location, page = self._send(cookie, csrf, conversion_id, confirm="yes", bed_clear="yes")
        self.assertEqual(code, 303)
        self.assertEqual(location, f"/convert?id={conversion_id}")
        self.assertIn("Sent.", page)
        self.send.assert_called_once()
        sent_path, sent_kwargs = self.send.call_args[0][0], self.send.call_args[1]
        self.assertTrue(str(sent_path).endswith("plate_1.gcode"))
        self.assertEqual(sent_kwargs, {"bed_clear": file_sha256(sent_path)})

    def test_each_send_outcome_is_saved_and_named(self):
        cookie, csrf, _page = self.session()
        for phase, started, expected in (
            (start_truth.PHASE_PREPARING, True, "preparing"),
            (start_truth.PHASE_AWAITING, False, "could not confirm"),
            (start_truth.PHASE_UNRESOLVED, False, "could not confirm"),
        ):
            with self.subTest(phase=phase):
                self.send.reset_mock(return_value=True, side_effect=True)
                token, conversion_id = self._ready_conversion(cookie, csrf)
                self.send.return_value = {"started": started, "phase": phase}
                code, _, page = self._send(cookie, token, conversion_id, confirm="yes", bed_clear="yes")
                self.assertEqual(code, 303)
                self.assertIn(expected, page)
                self.assertNotIn("the print was started", page)
                self.assertNotIn('action="/convert/send"', page)
                saved = convert.load_record(self.data, conversion_id)
                self.assertIn(saved["send"]["outcome"], ("preparing", "unconfirmed"))

    def test_a_reload_or_second_post_does_not_send_the_same_plate_again(self):
        cookie, csrf, _page = self.session()
        token, conversion_id = self._ready_conversion(cookie, csrf)
        self.send.return_value = {"started": True, "phase": start_truth.PHASE_EXECUTING}
        code, location, page = self._send(cookie, token, conversion_id, confirm="yes", bed_clear="yes")
        self.assertEqual(code, 303)
        self.assertIn("Sent.", page)
        self.assertNotIn('action="/convert/send"', page)
        self.assertEqual(convert.load_record(self.data, conversion_id)["send"]["outcome"], "started")
        # Reloading the result page is a GET and sends nothing.
        code, _, raw = self.request("GET", location, headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        self.assertIn("Sent.", raw.decode())
        # Posting the same confirmed form again (a resubmit or a second tab) is not repeated.
        code, _, page = self._send(cookie, token, conversion_id, confirm="yes", bed_clear="yes")
        self.assertEqual(code, 303)
        self.assertIn("already sent", page)
        self.send.assert_called_once()

    def test_a_refused_send_is_saved_and_may_be_tried_again(self):
        cookie, csrf, _page = self.session()
        token, conversion_id = self._ready_conversion(cookie, csrf)
        self.send.side_effect = SystemExit("REFUSED: the printer is busy")
        code, _, page = self._send(cookie, token, conversion_id, confirm="yes", bed_clear="yes")
        self.assertEqual(code, 303)
        self.assertIn("was not started", page)
        self.assertIn("printer is busy", page)
        self.assertNotIn("Sent.", page)
        self.assertEqual(convert.load_record(self.data, conversion_id)["send"]["outcome"], "refused")
        self.assertIn('action="/convert/send"', page)
        self.send.side_effect = None
        self.send.return_value = {"started": True, "phase": start_truth.PHASE_EXECUTING}
        code, _, page = self._send(cookie, token, conversion_id, confirm="yes", bed_clear="yes")
        self.assertIn("Sent.", page)
        self.assertEqual(self.send.call_count, 2)

    def test_a_send_that_exits_with_no_message_is_saved_not_a_500(self):
        cookie, csrf, _page = self.session()
        token, conversion_id = self._ready_conversion(cookie, csrf)
        self.send.side_effect = SystemExit()
        code, _, page = self._send(cookie, token, conversion_id, confirm="yes", bed_clear="yes")
        self.assertEqual(code, 303)
        self.assertIn("Could not confirm a start", page)
        self.assertEqual(convert.load_record(self.data, conversion_id)["send"]["outcome"], "unconfirmed")

    def test_a_send_that_raises_is_saved_as_unconfirmed_and_not_repeated(self):
        cookie, csrf, _page = self.session()
        token, conversion_id = self._ready_conversion(cookie, csrf)
        self.send.side_effect = RuntimeError("boom")
        code, _, page = self._send(cookie, token, conversion_id, confirm="yes", bed_clear="yes")
        self.assertEqual(code, 303)
        self.assertIn("Could not confirm a start", page)
        self.assertNotIn("boom", page)
        self.assertEqual(convert.load_record(self.data, conversion_id)["send"]["outcome"], "unconfirmed")
        code, _, page = self._send(cookie, token, conversion_id, confirm="yes", bed_clear="yes")
        self.assertIn("already sent", page)
        self.send.assert_called_once()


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

    def test_a_failure_with_no_message_is_still_readable(self):
        for exc in (RuntimeError(), SystemExit(), None):
            with self.subTest(exc=repr(exc)):
                self.assertEqual(convert.public_detail(exc), "")
                kind, sentence = convert.classify_failure(exc)
                self.assertTrue(sentence)

    def test_a_bed_failure_is_not_called_a_slicer_crash(self):
        kind, sentence = convert.classify_failure(
            RuntimeError("does not fit the 235 mm bed"))
        self.assertEqual(kind, "fit")
        self.assertIn("does not fit the bed", sentence)
