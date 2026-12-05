"""Phase 4 regressions: chat-level start verdicts and receipts stay truthful (#1947)."""
import asyncio
import json
from types import SimpleNamespace as S

import pytest

from print_handy.core import prepared_intake
from print_handy.runtime import print_next
from tests.pipeline.test_color_intake import state
from tests.pipeline.test_prepared_intake import Adapter, env  # noqa: F401


def _run_verdict(env, monkeypatch, outcome, *, mid):  # noqa: F811
    async def fake_start(target):
        if callable(outcome):
            return outcome()
        return outcome

    monkeypatch.setattr(print_next, "start", fake_start)
    event = S(
        source=S(chat_id="c1", thread_id=None, user_id="u", platform="discord"),
        message_id=mid,
        text="https://www.printables.com/model/1-ghost",
    )
    # Picks: One color for everything (2) -> slot 1 (0) -> Slice and print now (0)
    adapter = Adapter([2, 0, 0])
    asyncio.run(prepared_intake.prepare_link(event, adapter, state(), env.root, timeout=1))
    receipt = json.loads(next(env.root.glob("*.json")).read_text())
    return adapter, receipt


def test_confirmed_printing_verdict_posts_print_started(env, monkeypatch):  # noqa: F811
    """Only an executing/printing confirmation posts 'Print started:' and sets status=STARTED."""
    adapter, receipt = _run_verdict(
        env,
        monkeypatch,
        (True, 'START READBACK {"phase": "executing", "outcome": "printing"}'),
        mid="v-started",
    )
    assert receipt["status"] == "STARTED"
    assert receipt["started"] is True
    assert receipt["start_outcome"] == "executing"
    assert adapter.sent[-1].startswith("Print started:")


def test_preparing_verdict_posts_accepted_waiting_never_print_started(env, monkeypatch):  # noqa: F811
    """A preparing start posts 'Start accepted, waiting for the printer:' and never 'Print started:'."""
    adapter, receipt = _run_verdict(
        env,
        monkeypatch,
        (
            True,
            'START ACCEPTED {"file": "plate_1.gcode"}\n'
            'START READBACK {"phase": "preparing", "outcome": "preparing", "started": true}',
        ),
        mid="v-preparing",
    )
    assert receipt["status"] == "STARTED"
    assert receipt["started"] is True
    assert receipt["start_outcome"] == "preparing"
    assert adapter.sent[-1].startswith("Start accepted, waiting for the printer:")
    assert "Print started:" not in adapter.sent[-1]


@pytest.mark.parametrize(
    "payload",
    [
        (False, 'START READBACK {"phase": "awaiting_confirmation", "outcome": "unconfirmed"}'),
        (False, 'START READBACK {"phase": "preparing_or_unresolved", "outcome": "unknown"}'),
        (True, "START READBACK {broken"),
    ],
)
def test_uncertain_verdicts_never_post_print_started(env, monkeypatch, payload):  # noqa: F811
    """Unresolved or unreadable readbacks record START_PENDING and never claim 'Print started:'."""
    adapter, receipt = _run_verdict(env, monkeypatch, payload, mid="v-uncertain")
    assert receipt["status"] == "START_PENDING"
    assert receipt["started"] is None
    assert receipt["start_outcome"] == "unknown"
    assert all("Print started:" not in msg for msg in adapter.sent)


def test_not_started_refusal_verdict_never_claims_started(env, monkeypatch):  # noqa: F811
    """A clean pre-upload refusal records START_REFUSED, started=False, and guidance text."""
    adapter, receipt = _run_verdict(
        env,
        monkeypatch,
        (False, "REFUSED: printer is offline/unreachable. Nothing uploaded or started."),
        mid="v-refused",
    )
    assert receipt["status"] == "START_REFUSED"
    assert receipt["started"] is False
    assert receipt["start_outcome"] is None
    assert adapter.sent[-1].startswith("Didn't start:")
    assert "Nothing was uploaded or started" in adapter.sent[-1]
    assert all("Print started:" not in msg for msg in adapter.sent)


def test_abandoned_preupload_and_uncertain_stop_verdicts_are_truthful(env, monkeypatch):  # noqa: F811
    """Pre-upload cancellation is CANCELLED (started=False); post-launch Stop is START_UNCERTAIN."""
    def cancel_preupload():
        raise prepared_intake.Stopped("Cancelled.", uncertain=False)

    adapter_pre, receipt_pre = _run_verdict(env, monkeypatch, cancel_preupload, mid="v-cancel-pre")
    assert receipt_pre["status"] == "CANCELLED"
    assert receipt_pre["started"] is False
    assert "Cancelled after slicing. Nothing was uploaded or started." in adapter_pre.sent[-1]
    assert all("Print started:" not in msg for msg in adapter_pre.sent)

    for f in env.root.glob("*.json"):
        f.unlink()

    def cancel_uncertain():
        raise prepared_intake.Stopped(
            "UNCERTAIN: Stop was requested after print-now launched. The print-now process was stopped and reaped.",
            uncertain=True,
        )

    adapter_unc, receipt_unc = _run_verdict(env, monkeypatch, cancel_uncertain, mid="v-cancel-unc")
    assert receipt_unc["status"] == "START_UNCERTAIN"
    assert receipt_unc["started"] is None
    assert receipt_unc["start_outcome"] == "uncertain"
    assert "UNCERTAIN:" in adapter_unc.sent[-1]
    assert all("Print started:" not in msg for msg in adapter_unc.sent)
