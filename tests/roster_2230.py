"""Rosters for the #2230 section 7 tests: every shape, one name and one file name for all of them.

A roster is a sequence of kinds (``("u1", "ad5x")``); printers are ``p1``, ``p2`` ... in that order,
the first being the default. They all carry the same display name, so anything keyed by name, model or
position mixes them up. ``Fleet`` is their Moonraker transport: one simulated machine per host, every
request recorded. Nothing here contacts a printer.
"""
import copy
import io
import json
import urllib.error
import urllib.parse

from print_handy import settings
from print_handy.runtime import _config

NAME = "Workshop Printer"
FILENAME = "Cube_x_plate1.gcode"
MODELS = {"u1": "snapmaker.u1", "ad5x": "flashforge.ad5x"}
ROSTERS = {
    "U1 alone": ("u1",),
    "AD5X alone": ("ad5x",),
    "one of each, U1 first": ("u1", "ad5x"),
    "one of each, AD5X first": ("ad5x", "u1"),
    "two U1": ("u1", "u1"),
    "two AD5X": ("ad5x", "ad5x"),
    "three mixed": ("ad5x", "u1", "ad5x"),
    "four mixed": ("u1", "ad5x", "u1", "ad5x"),
}


def host(pid):
    return f"{pid}.test"


def url(pid):
    return f"http://{host(pid)}:7125"


def ids(kinds):
    return [f"p{index}" for index in range(1, len(kinds) + 1)]


def entries(kinds):
    return [{"id": pid, "name": NAME, "model": MODELS[kind], "moonraker_url": url(pid)}
            for pid, kind in zip(ids(kinds), kinds, strict=True)]


def load(tmp_path, roster, *, extra=None, name="roster.yaml"):
    """The roster through the real settings loader, with its state under ``tmp_path``."""
    config = {"paths": {"state_home": str(tmp_path / "home"), "archive": str(tmp_path / "archive")},
              "webui": {"enabled": True, "port": 8765, "controls_enabled": True},
              "discord": {"chat_id": "100"}, "printers": roster, **(extra or {})}
    path = tmp_path / name
    path.write_text(json.dumps(config))  # JSON is YAML
    return settings.load(local=path, user=False, environ={})


def install(monkeypatch, tmp_path, roster, **kwargs):
    """Make the roster this process's settings, as a service start would."""
    data = load(tmp_path, roster, **kwargs)
    base = _config.cfg()["paths"]
    data["paths"] = {**copy.deepcopy(base), **data["paths"]}
    monkeypatch.setattr(settings, "_override", data)
    monkeypatch.setattr(_config, "_override", data)
    monkeypatch.delenv("PRINT_HANDY_LAUNCH_DB", raising=False)
    monkeypatch.delenv("PRINTER_HARDWARE_STATE", raising=False)
    return data


class Reply(io.BytesIO):
    status = 200
    headers: dict = {}

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


class Fleet:
    """``urllib.request.urlopen`` for simulated Moonraker machines, keyed by host name."""

    def __init__(self, pids, *, filename=FILENAME):
        self.state = {host(pid): "printing" for pid in pids}
        self.progress = {host(pid): index / 10 for index, pid in enumerate(pids, 1)}
        self.filename = filename
        self.offline = set()
        self.requests = []  # (method, host, path)

    @property
    def commands(self):
        return [(where, path) for method, where, path in self.requests if method != "GET"]

    def __call__(self, request, *args, **kwargs):
        target = request if isinstance(request, str) else request.full_url
        parts = urllib.parse.urlsplit(target)
        method = "GET" if isinstance(request, str) else request.get_method()
        self.requests.append((method, parts.hostname, parts.path))
        if parts.hostname not in self.state or parts.hostname in self.offline:
            raise urllib.error.URLError(ConnectionRefusedError(111, "Connection refused"))
        if method == "POST":
            self.state[parts.hostname] = {"/printer/print/cancel": "cancelled", "/printer/print/pause": "paused",
                                          "/printer/print/resume": "printing"}.get(
                                              parts.path, self.state[parts.hostname])
            return Reply(b'{"result": "ok"}')
        status = {"print_stats": {"state": self.state[parts.hostname], "filename": self.filename, "info": {},
                                  "print_duration": 60.0},
                  "virtual_sdcard": {"progress": self.progress[parts.hostname]},
                  "webhooks": {"state": "ready"},
                  "extruder": {"temperature": 25.0, "target": 0.0},
                  "heater_bed": {"temperature": 25.0, "target": 0.0}}
        return Reply(json.dumps({"result": {"status": status}}).encode())
