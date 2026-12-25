"""Moonraker's [spoolman] component: the active spool, its live usage reports, and the proxy.

Moonraker charges the active spool itself while a print runs. That is how a one-spool print on the
AD5X is charged, so the simulator does it too, against the rig's real Spoolman.
"""
from __future__ import annotations

import json
import time
import urllib.error
import urllib.parse
import urllib.request

REPORT_EVERY_S = 5.0  # Moonraker's default sync_rate


class Spoolman:
    def __init__(self, url, spool_id=None):
        self.url = (url or "").rstrip("/")
        self.spool_id = spool_id
        self.pending = {}  # spool id -> mm not reported yet
        self.highest = 0.0
        self.last = time.monotonic()
        self.error = ""

    def extruded(self, total):
        """The extruder reached ``total`` mm; retractions do not count twice."""
        if total > self.highest:
            if self.spool_id is not None:
                self.pending[self.spool_id] = self.pending.get(self.spool_id, 0.0) + total - self.highest
            self.highest = total

    def due(self, force=False):
        """Take the usage to report now: [(spool id, mm)]."""
        if not self.url or not self.pending or not (force or time.monotonic() - self.last >= REPORT_EVERY_S):
            return []
        self.last = time.monotonic()
        taken, self.pending = list(self.pending.items()), {}
        return taken

    def report(self, usage):
        """Send usage; blocking, so call it off the loop. Returns what Spoolman did not take."""
        left = []
        for spool, length in usage:
            status, answer = self.request("PUT", f"/v1/spool/{spool}/use", body={"use_length": length})
            self.error = "" if status == 200 else f"spool {spool}: {status} {answer}"
            if status != 200:
                print(f"spoolman: usage not reported: {self.error}", flush=True)
                if status == 0:  # not reachable: keep it for the next report, as Moonraker does
                    left.append((spool, length))
        return left

    def request(self, method, path, query=None, body=None):
        """(HTTP status, decoded answer); status 0 when Spoolman cannot be reached."""
        if not path.startswith("/api"):
            path = "/api" + path
        if query:
            path += "?" + (query if isinstance(query, str) else urllib.parse.urlencode(query))
        request = urllib.request.Request(self.url + path, method=method,
                                         data=None if body is None else json.dumps(body).encode(),
                                         headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(request, timeout=10) as reply:
                raw, status = reply.read(), reply.status
        except urllib.error.HTTPError as exc:
            raw, status = exc.read(), exc.code
        except (OSError, ValueError) as exc:
            return 0, str(exc)
        try:
            return status, json.loads(raw) if raw else None
        except ValueError:
            return status, raw.decode("utf-8", "replace")
