"""One live simulator per test on a free port, driven over real sockets like the bot drives it."""
from __future__ import annotations

import asyncio
import json
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

SIM = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SIM))

from moonraker_sim.__main__ import serve  # noqa: E402


class Sim:
    def __init__(self, name, data, speed, spoolman_url=""):
        self.ready = threading.Event()
        self.failure = None
        self.thread = threading.Thread(target=self._run, args=(name, data, speed, spoolman_url), daemon=True)
        self.thread.start()
        assert self.ready.wait(10) and not self.failure, self.failure

    def _run(self, name, data, speed, spoolman_url):
        async def main():
            self.loop, self.stop = asyncio.get_running_loop(), asyncio.Event()
            try:
                self.printer, port, self.ticker, _ = await serve(name, 0, data=data, speed=speed, host="127.0.0.1",
                                                                 spoolman_url=spoolman_url)
                self.url = f"http://127.0.0.1:{port}"
            except Exception as exc:
                self.failure = exc
                raise
            finally:
                self.ready.set()
            await self.stop.wait()
            assert not self.ticker.done(), self.ticker
            self.ticker.cancel()
        asyncio.run(main())

    def close(self):
        self.loop.call_soon_threadsafe(self.stop.set)
        self.thread.join(5)

    def request(self, path, body=None, *, method=None, headers=None, timeout=10):
        """(status, decoded JSON) of one request."""
        data = body if isinstance(body, (bytes, type(None))) else json.dumps(body).encode()
        request = urllib.request.Request(self.url + path, data=data, method=method, headers=headers or {})
        try:
            with urllib.request.urlopen(request, timeout=timeout) as reply:
                status, raw = reply.status, reply.read()
        except urllib.error.HTTPError as exc:
            status, raw = exc.code, exc.read()
        try:
            return status, json.loads(raw)
        except ValueError:
            return status, raw.decode()

    def get(self, path):
        status, answer = self.request(path)
        assert status == 200, answer
        return answer["result"]

    def post(self, path, body=None):
        status, answer = self.request(path, body or {}, method="POST")
        assert status == 200, answer
        return answer["result"]

    def objects(self, query):
        return self.get("/printer/objects/query?" + query)["status"]

    def upload(self, name, content, **fields):
        content = content if isinstance(content, bytes) else content.encode()
        parts = [f'--b\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode()
                 for k, v in {"root": "gcodes", **fields}.items()]
        body = (b'--b\r\nContent-Disposition: form-data; name="file"; filename="' + name.encode()
                + b'"\r\nContent-Type: application/octet-stream\r\n\r\n' + content + b"\r\n" + b"".join(parts)
                + b"--b--\r\n")
        return self.request("/server/files/upload", body,
                            headers={"Content-Type": "multipart/form-data; boundary=b"})

    def demo(self, layers=20, tools="0"):
        return self.request(f"/_sim/demo.gcode?layers={layers}&tools={tools}")[1]

    def wait(self, want, seconds=15):
        """Poll until want(simulator state) is true, and return that state."""
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            state = self.get("/_sim/state")
            if want(state):
                return state
            time.sleep(0.02)
        raise AssertionError(f"gave up waiting; last state {state}")

    def wait_state(self, name, seconds=15):
        return self.wait(lambda s: s["state"] == name, seconds)


@pytest.fixture
def sim(tmp_path):
    running = []

    def start(name="klipper_generic", speed=300, spoolman_url=""):
        running.append(Sim(name, tmp_path / str(len(running)), speed, spoolman_url))
        return running[-1]
    yield start
    for one in running:
        one.close()
