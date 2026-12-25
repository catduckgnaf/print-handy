"""A slice worker that starts early waits here for its turn on the slicer (#2329).

An early first slice reads the model and writes the slicer's input before it needs the slicer.
Its worker may do that while another step holds the slicer lane. The parent then names a gate
file in the request and creates it once the lane is this worker's. No slicer starts before that.

A worker serves one request, so the gate is module state. Without a gate nothing waits.
"""
import os
import time
from pathlib import Path

POLL_S = 0.02
LIMIT_S = 60 * 60  # the longest a worker may live (owned_worker.DEADLINE_S), so none is left waiting
_gate = None      # the file to wait for, or None
_parent = None    # the process that creates it
_waited_s = 0.0


def use(path):
    """Wait for ``path`` before any slicer run in this process; None removes the gate."""
    global _gate, _parent, _waited_s
    _gate = None if path is None else Path(path)
    _parent = os.getppid()
    _waited_s = 0.0


def _pause():
    time.sleep(POLL_S)


def wait():
    """Return once this process may start a slicer."""
    global _waited_s
    if _gate is None or _gate.exists():
        return
    started = time.monotonic()
    while not _gate.exists():
        if os.getppid() != _parent or time.monotonic() - started > LIMIT_S:
            raise RuntimeError('this slice never got its turn on the slicer')
        _pause()
    _waited_s += time.monotonic() - started


def waited_s():
    """Seconds spent waiting so far. This is queue time, not slicer or Python work."""
    return _waited_s
