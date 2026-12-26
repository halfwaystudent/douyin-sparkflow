"""Receipt-only delayed verification wiring and scheduler isolation."""

import asyncio
import hashlib
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock, patch

from core import tasks
from scripts import cron_runner

try:
    from core import receipt_recheck  # noqa: F401 - provided by the paired core change
except ImportError:  # Keep static wiring collection usable during parallel checkout edits.
    receipt_recheck = None


NOW = "2026-12-03T00:30:00+00:00"


def _account():
    return {
        "account_ref": "account-1",
        "unique_id": "42",
        "username": "alice",
        "login_generation": "login-1",
        "targets": ["friend"],
    }


def _strong_receipt():
    return {
        "call": "message_send",
        "httpStatus": 200,
        "ok": True,
        "protoOk": True,
        "clientMessageFingerprint": "c" * 32,
        "serverMessageFingerprint": "s" * 32,
    }


def test_receipt_only_enqueue_runs_inside_same_user_data_mutator(monkeypatch):
    stored = _account()
    caller = dict(stored)
    observed = {}

    def update_user_data(mutator, force_reload=False):
        observed["in_mutator"] = True
        result, changed = mutator([stored])
        observed["in_mutator"] = False
        assert force_reload is True
        assert changed is True
        return result

    def enqueue(account, target_name, **metadata):
        assert observed["in_mutator"] is True
        history = account["message_history"][target_name]
        assert history["status"] == "sent_receipt_only"
        observed["metadata"] = metadata
        # Match the public core API side effect and return contract.
        queue = account.setdefault("receipt_recheck_queue", [])
        job = {
            "attemptId": "attempt-1",
            "dueAt": "2026-12-03T00:31:30+00:00",
            "state": "pending",
        }
        queue.append(job)
        return job

    baseline = "baseline-client-id"
    with patch.object(tasks, "update_user_data", side_effect=update_user_data), patch(
        "core.receipt_recheck.enqueue_on_receipt_only", side_effect=enqueue
    ):
        tasks._persist_browser_send_success(
            caller,
            "friend",
            "secret message body",
            NOW,
            server_receipt=_strong_receipt(),
            dom_bubble_seen=False,
            original_sent_at=NOW,
            baseline_client_id=baseline,
            baseline_created_ms=1764721750000,
            dispatch_ms=1764721800000,
        )

    metadata = observed["metadata"]
    assert metadata == {
        "sent_at": NOW,
        "dispatched_at_ms": 1764721800000,
        "baseline_client_fingerprint": hashlib.sha256(baseline.encode()).hexdigest(),
        "baseline_created_ms": 1764721750000,
        "receipt_client_fingerprint": "c" * 32,
        "receipt_server_fingerprint": "s" * 32,
        "now": datetime.fromisoformat(NOW),
    }
    persisted = stored["message_history"]["friend"]
    assert persisted["receiptRecheckAttemptId"] == "attempt-1"
    assert persisted["delayedVerificationDueAt"] == "2026-12-03T00:31:30+00:00"
    target_ref = tasks.streak_state.resolve_target_ref(stored, "friend")
    state = stored["target_states"][target_ref]
    assert state["receiptRecheckAttemptId"] == "attempt-1"
    assert state["delayedVerificationDueAt"] == "2026-12-03T00:31:30+00:00"
    assert state["confirmationLevel"] == "receipt_only"
    assert state["needsVerification"] is True
    assert state["confirmationSource"] == "cdp_message_send_receipt_without_dom_bubble"
    # The queue and API metadata contain no body-derived text.
    assert "secret message body" not in repr(stored["receipt_recheck_queue"])
    assert "message" not in metadata


def test_enqueue_is_not_called_when_dom_bubble_is_seen():
    stored = _account()

    def update_user_data(mutator, force_reload=False):
        result, changed = mutator([stored])
        assert changed
        return result

    with patch.object(tasks, "update_user_data", side_effect=update_user_data), patch(
        "core.receipt_recheck.enqueue_on_receipt_only"
    ) as enqueue:
        tasks._persist_browser_send_success(
            dict(stored),
            "friend",
            "body",
            NOW,
            server_receipt=_strong_receipt(),
            dom_bubble_seen=True,
        )
    enqueue.assert_not_called()


def test_cron_tick_requires_idle_processes_and_runs_async_dispatcher():
    dispatcher = Mock()
    dispatcher.tick.return_value = asyncio.sleep(0, result={"status": "idle"})
    busy = Mock()
    busy.poll.return_value = None

    assert cron_runner._tick_receipt_rechecks(dispatcher, task_process=busy) is None
    dispatcher.tick.assert_not_called()

    assert cron_runner._tick_receipt_rechecks(dispatcher) == {"status": "idle"}
    dispatcher.tick.assert_called_once_with()


def test_cron_source_runs_recheck_in_one_shot_child_and_isolates_failures():
    source = Path(cron_runner.__file__).read_text(encoding="utf-8")
    assert "scripts/receipt_recheck_job.py" in source
    assert "ReceiptRecheckDispatcher()" not in source.split("def run_loop", 1)[1]
    assert 'time.sleep(15)' in source
    assert "receipt recheck unavailable" in source
    loop_body = source.split("def run_loop", 1)[1]
    spawn = loop_body.rindex('scripts/receipt_recheck_job.py')
    assert loop_body.index("personal.tick()") < spawn
    assert loop_body.index("line_should_run(") < spawn
