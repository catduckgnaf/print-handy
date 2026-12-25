"""Sliced-plate downloads for web chat, bound to the session that sliced them (#1450).

The Workflow page these were written for is retired (#2331): chat runs the
same intake and links its plates here. An intake receipt records the chat
thread it ran in, and a web session's scope is that thread, so a session is
served exactly the sliced files its own receipts name. A receipt from
another session names nothing here.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

from .. import settings
from . import sliced


_CONTENT_TYPES = {".gcode": "text/plain; charset=utf-8",
                  ".3mf": "application/octet-stream"}


def intake_root(data) -> Path:
    """The folder intake receipts live in, for these settings."""
    return settings.state_dir(data) / "model-link-intakes"


def archive_root(data) -> Path:
    """The job archive sliced plates are written under, for these settings."""
    from . import data as data_module
    return data_module.archive_root(data)


def _receipts(data):
    """Every readable intake receipt, newest first by file mtime."""
    root = intake_root(data)
    try:
        files = sorted(root.glob("*.json"), key=lambda p: p.stat().st_mtime,
                       reverse=True)
    except OSError:
        return []
    rows = []
    for path in files:
        try:
            receipt = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(receipt, dict):
            rows.append(receipt)
    return rows


def _for_scope(receipt, scope):
    """A receipt belongs to the web session whose scope it ran in."""
    return (receipt.get("platform") == "webui"
            and str(receipt.get("thread_id") or "") == str(scope or ""))


def download_url_for_path(data, path):
    """The receipt-scoped download URL for a sliced file, or None.

    The URL only serves a file when the requesting session owns that
    receipt (:func:`download_target`). Another scope gets 404.
    """
    try:
        wanted = Path(str(path)).resolve()
    except OSError:
        return None
    for receipt in _receipts(data):
        intake = str(receipt.get("intake_id") or "")
        if not intake:
            continue
        for index, raw in enumerate(receipt.get("gcodes") or []):
            try:
                if Path(str(raw)).resolve() == wanted:
                    return f"/workflow/download/{intake}/{index}"
            except OSError:
                continue
    return None


def receipt_for(data, scope, intake_id):
    """This session's receipt with this intake id, or None.

    The scope check is the authorization: an intake id from another
    session's workflow names nothing here."""
    for receipt in _receipts(data):
        if receipt.get("intake_id") == intake_id and _for_scope(receipt, scope):
            return receipt
    return None


def download_target(data, scope, intake_id, index):
    """The ``index``-th sliced file of this session's receipt, or None.

    Only a file the receipt itself names (its ``gcodes``, recorded at
    slice time) can be served, and only while it is still there. The
    receipt is not trusted for what kind of file that is: the name must
    be a plate file name (.gcode or .gcode.3mf), the rule the Sliced
    files page applies, so a receipt can never hand out anything else
    (review of #1464)."""
    if not re.fullmatch(r"[0-9]{1,4}", str(index or "")):
        return None
    receipt = receipt_for(data, scope, intake_id)
    if receipt is None:
        return None
    gcodes = receipt.get("gcodes") or []
    if int(index) >= len(gcodes):
        return None
    try:
        path = Path(str(gcodes[int(index)])).resolve()
    except OSError:
        return None
    if not sliced._PLATE_NAME.fullmatch(path.name) or not path.is_file():
        return None
    # Receipts record output paths, but may be stale or modified. Only serve
    # a plate that remains inside the configured archive, matching /sliced.
    try:
        # Plates are written under the job archive, not beside the receipts
        # (#1514 checked the receipts folder, so every real download was 404).
        archive = archive_root(data).resolve()
        if not path.is_relative_to(archive):
            return None
    except (OSError, ValueError):
        return None
    return path


def content_type(path):
    """The download's content type: a .gcode.3mf is a package, a .gcode is text."""
    if path.name.endswith(".3mf"):
        return _CONTENT_TYPES[".3mf"]
    return _CONTENT_TYPES[".gcode"]


__all__ = ["content_type", "download_target", "download_url_for_path", "intake_root", "receipt_for"]
