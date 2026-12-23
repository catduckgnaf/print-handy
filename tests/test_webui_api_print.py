"""#2130: header-token slice-and-start for one inbox model.

Fake idle checks and a fake child-process runner only: nothing here
slices, opens a socket to a printer or starts a print.
"""
import http.client
import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from print_handy import settings
from print_handy.core import printer_state
from print_handy.webui import api_print, server, upload

TOKEN = "print-test-token"
PRINTER = "flashforge-ad5x"
SHA = "a" * 64


def load_settings(tmp, extra="", environ=None):
    local = Path(tmp) / "local.yaml"
    local.write_text(f"paths:\n  state_home: {tmp}/hermes\n{extra}")
    return settings.load(local=local, environ={} if environ is None else environ)


def enabled(tmp):
    data = load_settings(tmp, "webui:\n  controls_enabled: true\n")
    folder = upload.inbox_dir(data)
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "benchy.stl").write_bytes(b"solid benchy\nendsolid benchy\n")
    return data


class FakeAdapter:
    connection = "fake_lan"

    def fact(self, name):
        return {"max_hotend_c": 300, "max_bed_c": 110}[name]


def idle(_printer_id):
    return None


def loaded(_printer_id, slot):
    if slot > 4:
        raise ValueError(f"slot {slot} is not on this printer")


class Runner:
    """Answers the two child processes in order and records their argv."""

    def __init__(self, *answers):
        self.answers = list(answers)
        self.argv = []

    def __call__(self, argv, timeout):
        self.argv.append(list(argv))
        return self.answers.pop(0)


SLICED = (0, "SLICE TEMPERATURES: PLA\nINBOX SLICED " + json.dumps(
    {"gcode": "/x/benchy.gcode", "gcode_sha256": SHA, "job_json": "/x/JOB.json"}))
BODY = {"file": "benchy.stl", "slot": 3, "bed_c": 40, "bed_clear_confirmed": True}


class StartTests(unittest.TestCase):
    def setUp(self):
        api_print._reset_for_tests()
        self.addCleanup(api_print._reset_for_tests)

    def start(self, data, body=BODY, run=None, idle_check=idle):
        return api_print.start(data, PRINTER, body, adapter=FakeAdapter(), idle_check=idle_check,
                               run=run or Runner(), slot_check=loaded, background=False)

    def test_controls_off_is_403_and_runs_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = Runner()
            code, payload = self.start(load_settings(tmp), run=run)
        self.assertEqual(code, 403)
        self.assertFalse(payload["ok"])
        self.assertEqual(run.argv, [])

    def test_unknown_printer_is_404(self):
        with tempfile.TemporaryDirectory() as tmp:
            code, _ = api_print.start(enabled(tmp), "nope", BODY, adapter=FakeAdapter(),
                                      idle_check=idle, run=Runner(), slot_check=loaded, background=False)
        self.assertEqual(code, 404)

    def test_bad_input_is_400_and_runs_nothing(self):
        cases = {
            "no bed clear": {**BODY, "bed_clear_confirmed": None},
            "bed clear not true": {**BODY, "bed_clear_confirmed": "yes"},
            "no file": {**BODY, "file": None},
            "not in inbox": {**BODY, "file": "other.stl"},
            "path outside inbox": {**BODY, "file": "../hermes/x.stl"},
            "slot zero": {**BODY, "slot": 0},
            "slot bool": {**BODY, "slot": True},
            "slot text": {**BODY, "slot": "3"},
            "slot not on the printer": {**BODY, "slot": 7},
            "bed above limit": {**BODY, "bed_c": 111},
            "bed below one": {**BODY, "bed_c": 0.5},
            "bed zero": {**BODY, "bed_c": 0},
            "bed text": {**BODY, "bed_c": "40"},
            "bed nan": {**BODY, "bed_c": float("nan")},
            "not an object": ["benchy.stl"],
        }
        with tempfile.TemporaryDirectory() as tmp:
            data = enabled(tmp)
            for name, body in cases.items():
                with self.subTest(name):
                    run = Runner()
                    code, payload = self.start(data, body=body, run=run)
                    self.assertEqual(code, 400, payload)
                    self.assertIn("Nothing started", payload["reason"])
                    self.assertEqual(run.argv, [])

    def test_missing_bed_clear_names_the_confirmation(self):
        with tempfile.TemporaryDirectory() as tmp:
            _, payload = self.start(enabled(tmp), body={k: v for k, v in BODY.items()
                                                        if k != "bed_clear_confirmed"})
        self.assertIn('"bed_clear_confirmed": true', payload["reason"])

    def test_bed_below_one_degree_is_refused_in_api_and_job_override(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = enabled(tmp)
            run = Runner()
            code, payload = self.start(data, body={**BODY, "bed_c": 0.5}, run=run)
            self.assertEqual(code, 400, payload)
            self.assertIn("from 1 to 110", payload["reason"])
            self.assertEqual(run.argv, [])
            ok_run = Runner(SLICED, (0, "PRINT STARTED {}\n"))
            code, payload = self.start(data, body={**BODY, "bed_c": 1}, run=ok_run)
            self.assertEqual(code, 202, payload)
        with self.assertRaisesRegex(ValueError, "1 to 300"):
            printer_state.job_bed_override(0.5)
        self.assertEqual(printer_state.job_bed_override(1), 1)

    def test_busy_printer_is_409(self):
        def printing(_printer_id):
            raise RuntimeError("printer is not idle (printing, other.gcode, Printing)")
        with tempfile.TemporaryDirectory() as tmp:
            run = Runner()
            code, payload = self.start(enabled(tmp), run=run, idle_check=printing)
        self.assertEqual(code, 409)
        self.assertIn("printing", payload["reason"])
        self.assertEqual(run.argv, [])

    def test_second_job_for_the_same_printer_is_409(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = enabled(tmp)
            code, first = self.start(data)
            # A job still slicing holds the printer.
            api_print._JOBS[first["job"]]["state"] = "slicing"
            code, payload = self.start(data)
        self.assertEqual(code, 409)
        self.assertIn(first["job"], payload["reason"])

    def test_happy_path_slices_at_the_bed_target_then_starts_that_gcode(self):
        run = Runner(SLICED, (0, "PRINT STARTED benchy.gcode"))
        with tempfile.TemporaryDirectory() as tmp:
            data = enabled(tmp)
            code, payload = self.start(data, run=run)
            self.assertEqual(code, 202)
            self.assertEqual(payload["state"], "queued")
            status_code, job = api_print.status(data, PRINTER, payload["job"])
        slice_argv, start_argv = run.argv
        self.assertEqual(slice_argv[slice_argv.index("inbox-slice") + 1:],
                         [str(upload.inbox_dir(data) / "benchy.stl"), "--printer-id", PRINTER,
                          "--slot", "3", "--bed-c", "40"])
        self.assertEqual(start_argv[start_argv.index("print-now") + 1:],
                         ["/x/benchy.gcode", "--bed-clear-sha256", SHA, "--bed-clear-printer", PRINTER])
        self.assertNotIn("--yolo", start_argv)
        self.assertEqual(status_code, 200)
        self.assertEqual(job["state"], "started")
        self.assertEqual(job["gcode_sha256"], SHA)
        self.assertEqual(job["bed_c"], 40)

    def test_no_bed_target_slices_at_the_saved_defaults(self):
        run = Runner(SLICED, (0, "started"))
        body = {k: v for k, v in BODY.items() if k != "bed_c"}
        with tempfile.TemporaryDirectory() as tmp:
            self.start(enabled(tmp), body=body, run=run)
        self.assertNotIn("--bed-c", run.argv[0])

    def test_a_pipeline_question_refuses_and_starts_nothing(self):
        run = Runner((1, "REFUSED: the model needs color choices; start it from the chat or the "
                         "Web UI. Nothing uploaded or started."))
        with tempfile.TemporaryDirectory() as tmp:
            data = enabled(tmp)
            _, payload = self.start(data, run=run)
            _, job = api_print.status(data, PRINTER, payload["job"])
        self.assertEqual(len(run.argv), 1)
        self.assertEqual(job["state"], "refused")
        self.assertIn("color choices", job["detail"])

    def test_slice_timeout_refuses(self):
        run = Runner((None, ""))
        with tempfile.TemporaryDirectory() as tmp:
            data = enabled(tmp)
            _, payload = self.start(data, run=run)
            _, job = api_print.status(data, PRINTER, payload["job"])
        self.assertEqual((len(run.argv), job["state"]), (1, "refused"))

    def test_print_now_refusal_and_uncertain_outcomes(self):
        for answer, state in (((1, "REFUSED: bed mesh is stale. Nothing started."), "refused"),
                              ((1, "UNCERTAIN: the start was sent and then failed: timeout"), "uncertain"),
                              ((None, ""), "uncertain")):
            with self.subTest(state), tempfile.TemporaryDirectory() as tmp:
                api_print._reset_for_tests()
                data = enabled(tmp)
                _, payload = self.start(data, run=Runner(SLICED, answer))
                _, job = api_print.status(data, PRINTER, payload["job"])
                self.assertEqual(job["state"], state)

    def test_print_now_outcome_follows_the_explicit_refused_line(self):
        # Only a last line that starts with REFUSED: means nothing started (print_next's rule);
        # every other end that is not a clean confirmed start is uncertain, never refused.
        polled = ("START READBACK " + json.dumps(
            {"started": False, "accepted": False, "file": "benchy.gcode", "phase": "awaiting_confirmation",
             "outcome": "unknown", "message": "PrusaLink submission did not complete; do not resubmit"})
            + "\nPrusaLink submission failed or uncertain: timed out. Do not resubmit without "
              "checking printer status.")
        unresolved = ("UNCERTAIN: the start was sent, but reading the printer back failed (503); do not "
                      "resubmit\nSTART READBACK " + json.dumps(
                          {"started": False, "phase": "awaiting_confirmation", "outcome": "unknown"}))
        confirmed = "PRINT STARTED benchy.gcode\nSTART READBACK " + json.dumps(
            {"started": True, "phase": "executing", "outcome": "printing"})
        cases = (
            ("submission failed, non-zero", (1, polled), "uncertain"),
            ("child killed by a signal", (-9, ""), "uncertain"),
            ("traceback after the start", (1, "Traceback (most recent call last):\nOSError: reset"),
             "uncertain"),
            ("exit 0 with an unresolved start", (0, unresolved), "uncertain"),
            ("exit 0 with a cut-off outcome line", (0, 'START READBACK {"phase": "awai'), "uncertain"),
            ("explicit refusal", (2, "G-CODE OK: benchy.gcode\nREFUSED: bed mesh is stale. Nothing "
                                     "uploaded or started."), "refused"),
            ("exit 0 with a confirmed start", (0, confirmed), "started"),
            ("exit 0 with no outcome line", (0, "PRINT STARTED benchy.gcode"), "started"),
        )
        for name, answer, state in cases:
            with self.subTest(name), tempfile.TemporaryDirectory() as tmp:
                api_print._reset_for_tests()
                data = enabled(tmp)
                _, payload = self.start(data, run=Runner(SLICED, answer))
                _, job = api_print.status(data, PRINTER, payload["job"])
                self.assertEqual(job["state"], state)

    def test_an_uncertain_start_holds_the_printer_until_the_launch_is_reconciled(self):
        unresolved = (0, "UNCERTAIN: readback failed\nSTART READBACK " + json.dumps(
            {"phase": "awaiting_confirmation", "outcome": "unknown"}))
        lease = {"phase": "uncertain", "remote": "benchy.gcode"}
        with tempfile.TemporaryDirectory() as tmp:
            data = enabled(tmp)
            _, first = self.start(data, run=Runner(SLICED, unresolved))
            self.assertEqual(api_print.status(data, PRINTER, first["job"])[1]["state"], "uncertain")
            for held, expected in ((lambda _p: lease, 409), (self._unreadable_lease, 409),
                                   (lambda _p: None, 202)):
                run = Runner(SLICED, (0, "PRINT STARTED benchy.gcode"))
                code, payload = api_print.start(data, PRINTER, BODY, adapter=FakeAdapter(), idle_check=idle,
                                                run=run, slot_check=loaded, lease_check=held,
                                                background=False)
                with self.subTest(expected=expected, held=held):
                    self.assertEqual(code, expected)
                    if expected == 409:
                        self.assertIn(first["job"], payload["reason"])
                        self.assertIn("until it is settled", payload["reason"])
                        self.assertNotIn("reconcile-launch", payload["reason"])
                        self.assertEqual(run.argv, [])

    @staticmethod
    def _unreadable_lease(_printer_id):
        raise OSError("database is locked")

    def test_status_of_an_unknown_job_or_another_printer_is_404(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = enabled(tmp)
            _, payload = self.start(data, run=Runner(SLICED, (0, "started")))
            self.assertEqual(api_print.status(data, PRINTER, "nope")[0], 404)
            self.assertEqual(api_print.status(data, "other-printer", payload["job"])[0], 404)


class BedOverrideTests(unittest.TestCase):
    STATE = {"spool": {"material": "PLA", "spoolman_id": 5}, "nozzle": {"diameter_mm": 0.4}}

    def test_override_sets_both_bed_layers_and_names_its_source(self):
        plain, _ = printer_state.slice_temperatures(dict(self.STATE), printer_model="klipper.generic")
        temps, resolution = printer_state.slice_temperatures(
            {**self.STATE, printer_state.JOB_BED_OVERRIDE_KEY: 40}, printer_model="klipper.generic")
        self.assertEqual(temps, {**plain, "bed": 40})
        self.assertEqual(resolution["layer_temperatures"]["bed"], 40)
        self.assertEqual(resolution["sources"]["bed"], "job override")

    def test_override_also_replaces_a_stored_first_layer_bed(self):
        state = {**self.STATE, "temps_c": {"nozzle": 205, "bed": 55, "bed_initial_layer": 58},
                 "temperature_resolution": {"material": "PLA", "spoolman_id": 5},
                 printer_state.JOB_BED_OVERRIDE_KEY: 40}
        temps, resolution = printer_state.slice_temperatures(state)
        self.assertEqual((temps["nozzle"], temps["bed"], temps["bed_initial_layer"]), (205, 40, 40))
        self.assertEqual(resolution["layer_temperatures"], {"nozzle": 205, "bed": 40})

    def test_with_job_bed_override_validates(self):
        self.assertIs(printer_state.with_job_bed_override(self.STATE, {}), self.STATE)
        self.assertEqual(printer_state.with_job_bed_override(self.STATE, {"bed_override_c": 40.0})
                         [printer_state.JOB_BED_OVERRIDE_KEY], 40)
        for bad in (0, 0.5, -5, 301, True, "40", float("inf")):
            with self.subTest(bad), self.assertRaises(ValueError):
                printer_state.with_job_bed_override(self.STATE, {"bed_override_c": bad})


class RouteTests(unittest.TestCase):
    def serve(self, tmp, **funcs):
        environ = {"WEBUI_ACCESS_TOKEN": TOKEN}
        data = load_settings(tmp, "webui:\n  enabled: true\n  port: 8765\n", environ=environ)
        httpd = server.make_server(data, environ=environ, port=0, snapshot_func=lambda: {}, **funcs)
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(httpd.shutdown)
        self.addCleanup(httpd.server_close)
        return httpd.server_address[1]

    def request(self, port, method, path, body=None, token=TOKEN, content_type="application/json"):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            headers = {k: v for k, v in {"Content-Type": content_type,
                                         server.TOKEN_HEADER: token}.items() if v}
            conn.request(method, path, body=body, headers=headers)
            response = conn.getresponse()
            return response.status, json.loads(response.read().decode() or "{}")
        finally:
            conn.close()

    def test_post_needs_the_header_and_json_then_dispatches(self):
        seen = []

        def fake_start(printer_id, body):
            seen.append((printer_id, body))
            return 202, {"ok": True, "job": "j1", "state": "queued"}

        with tempfile.TemporaryDirectory() as tmp:
            port = self.serve(tmp, print_start_func=fake_start)
            path = f"/api/printers/{PRINTER}/print"
            body = json.dumps(BODY)
            self.assertEqual(self.request(port, "POST", path, body, token="")[0], 401)
            self.assertEqual(self.request(port, "POST", path, body, token="wrong")[0], 401)
            self.assertEqual(self.request(port, "POST", path, "file=benchy.stl",
                                          content_type="application/x-www-form-urlencoded")[0], 415)
            self.assertEqual(self.request(port, "POST", path, "{nope")[0], 400)
            code, payload = self.request(port, "POST", path, body)
        self.assertEqual((code, payload["job"]), (202, "j1"))
        self.assertEqual(seen, [(PRINTER, BODY)])

    def test_get_status_dispatches(self):
        seen = []

        def fake_status(printer_id, job_id):
            seen.append((printer_id, job_id))
            return 200, {"ok": True, "job": job_id, "state": "slicing"}

        with tempfile.TemporaryDirectory() as tmp:
            port = self.serve(tmp, print_status_func=fake_status)
            code, payload = self.request(port, "GET", f"/api/printers/{PRINTER}/print/j1")
            self.assertEqual(self.request(port, "GET", f"/api/printers/{PRINTER}/print/j1",
                                          token="wrong")[0], 401)
        self.assertEqual((code, payload["state"]), (200, "slicing"))
        self.assertEqual(seen, [(PRINTER, "j1")])


class EndToEndRouteTests(unittest.TestCase):
    """The real route, handler and api_print job, with only the child processes and
    the printer reads faked: POST queues, the background job runs, GET reads it."""

    request = RouteTests.request

    def test_route_runs_the_real_job_through_to_started(self):
        api_print._reset_for_tests()
        self.addCleanup(api_print._reset_for_tests)
        run = Runner(SLICED, (0, "PRINT STARTED benchy.gcode"))
        environ = {"WEBUI_ACCESS_TOKEN": TOKEN}
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(api_print, "default_run", run), \
                mock.patch.object(api_print, "default_idle_check", idle), \
                mock.patch.object(api_print, "default_slot_check", loaded), \
                mock.patch.object(api_print.controls_module, "temperature_limit", lambda *a, **k: 110):
            data = load_settings(tmp, "webui:\n  enabled: true\n  port: 8765\n  controls_enabled: true\n",
                                 environ=environ)
            folder = upload.inbox_dir(data)
            folder.mkdir(parents=True, exist_ok=True)
            (folder / "benchy.stl").write_bytes(b"solid benchy\nendsolid benchy\n")
            httpd = server.make_server(data, environ=environ, port=0, snapshot_func=lambda: {})
            threading.Thread(target=httpd.serve_forever, daemon=True).start()
            self.addCleanup(httpd.server_close)
            self.addCleanup(httpd.shutdown)
            port = httpd.server_address[1]
            self.assertEqual(self.request(port, "POST", f"/api/printers/{PRINTER}/print",
                                          json.dumps({**BODY, "bed_c": 111}))[0], 400)
            code, payload = self.request(port, "POST", f"/api/printers/{PRINTER}/print", json.dumps(BODY))
            self.assertEqual((code, payload["state"]), (202, "queued"))
            deadline = time.monotonic() + 5
            while True:
                _, job = self.request(port, "GET", f"/api/printers/{PRINTER}/print/{payload['job']}")
                if job["state"] in api_print.FINAL or time.monotonic() > deadline:
                    break
                time.sleep(0.02)
        self.assertEqual(job["state"], "started")
        self.assertIn("--bed-c", run.argv[0])
        self.assertEqual(run.argv[1][-4:], ["--bed-clear-sha256", SHA, "--bed-clear-printer", PRINTER])


if __name__ == "__main__":
    unittest.main()
