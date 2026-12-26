import unittest
from datetime import datetime, timedelta, timezone

from core import streak_state
from webui import app_helpers


NOW = datetime(2026, 9, 15, 11, 0, tzinfo=timezone.utc)
TARGET = "Alice"


def iso(value):
    return value.isoformat(timespec="seconds")


def confirmed_state(at):
    return {
        "status": streak_state.STATE_SEND_CONFIRMED,
        "sentAt": iso(at),
        "confirmedAt": iso(at),
    }


def reset_state(at, **extra):
    return {
        "status": streak_state.STATE_FAILED_RETRYABLE,
        "lastErrorCategory": "send_unconfirmed",
        "lastAttemptAt": iso(at),
        "resetAt": iso(at),
        **extra,
    }


class ManualResetTombstoneTests(unittest.TestCase):
    def test_parseable_reset_at_is_the_explicit_reset_marker(self):
        reset_at = NOW
        state = {
            "status": streak_state.STATE_PENDING,
            "resetAt": iso(reset_at),
            "sentAt": iso(reset_at + timedelta(minutes=5)),
            "lastAttemptAt": iso(reset_at + timedelta(minutes=10)),
        }

        self.assertEqual(reset_at, streak_state._state_observation_time(state))

        malformed = dict(state, resetAt="not-a-time")
        self.assertEqual(
            reset_at + timedelta(minutes=10),
            streak_state._state_observation_time(malformed),
        )

    def test_prefer_state_uses_event_time_and_reset_wins_a_tie(self):
        reset = reset_state(NOW)
        older_confirmation = confirmed_state(NOW - timedelta(seconds=1))
        tied_confirmation = confirmed_state(NOW)
        newer_confirmation = confirmed_state(NOW + timedelta(seconds=1))

        self.assertTrue(streak_state._prefer_state(reset, older_confirmation))
        self.assertFalse(streak_state._prefer_state(older_confirmation, reset))
        self.assertTrue(streak_state._prefer_state(reset, tied_confirmation))
        self.assertFalse(streak_state._prefer_state(tied_confirmation, reset))
        self.assertFalse(streak_state._prefer_state(reset, newer_confirmation))
        self.assertTrue(streak_state._prefer_state(newer_confirmation, reset))

    def test_merge_legacy_uses_event_time_and_reset_wins_a_tie(self):
        reset = reset_state(NOW)
        older_confirmation = confirmed_state(NOW - timedelta(seconds=1))
        tied_confirmation = confirmed_state(NOW)
        newer_confirmation = confirmed_state(NOW + timedelta(seconds=1))

        self.assertTrue(
            streak_state._should_merge_legacy_state(older_confirmation, reset)
        )
        self.assertFalse(
            streak_state._should_merge_legacy_state(reset, older_confirmation)
        )
        self.assertTrue(
            streak_state._should_merge_legacy_state(tied_confirmation, reset)
        )
        self.assertFalse(
            streak_state._should_merge_legacy_state(reset, tied_confirmation)
        )
        self.assertFalse(
            streak_state._should_merge_legacy_state(newer_confirmation, reset)
        )
        self.assertTrue(
            streak_state._should_merge_legacy_state(reset, newer_confirmation)
        )

    def test_history_reset_tombstone_suppresses_older_strong_history(self):
        reset_at = NOW
        account = {
            "targets": [TARGET],
            "target_refs": {"Alice Old": "sec:1", TARGET: "sec:1"},
            "message_history": {
                "Alice Old": {
                    "status": "confirmed",
                    "confirmationLevel": "strong",
                    "sentAt": iso(reset_at - timedelta(minutes=10)),
                },
                TARGET: {
                    "status": "confirmed",
                    "confirmationLevel": "strong",
                    "sentAt": iso(reset_at - timedelta(minutes=10)),
                    "resetAt": iso(reset_at),
                },
            },
        }

        state = streak_state.target_state(account, TARGET, reset_at)

        self.assertEqual(streak_state.STATE_FAILED_RETRYABLE, state["status"])
        self.assertEqual("send_unconfirmed", state["lastErrorCategory"])
        self.assertEqual(iso(reset_at), state["resetAt"])
        self.assertEqual("manual_reset", state["confirmationSource"])

    def test_reset_with_retained_old_sent_at_beats_newer_alias_history(self):
        reset_at = NOW
        account = {
            "targets": [TARGET],
            "target_refs": {"Alice Old": "sec:1", TARGET: "sec:1"},
            "message_history": {
                "Alice Old": {
                    "status": "confirmed",
                    "confirmationLevel": "strong",
                    "sentAt": iso(reset_at - timedelta(minutes=1)),
                },
                TARGET: {
                    "status": "unconfirmed",
                    "confirmationLevel": "strong",
                    "sentAt": iso(reset_at - timedelta(days=1)),
                    "resetAt": iso(reset_at),
                },
            },
        }

        state = streak_state.target_state(account, TARGET, reset_at)

        self.assertEqual(streak_state.STATE_FAILED_RETRYABLE, state["status"])
        self.assertEqual(iso(reset_at), state["resetAt"])

    def test_failure_queue_manual_reset_suppresses_older_strong_history(self):
        reset_at = NOW
        account = {
            "targets": [TARGET],
            "message_history": {
                TARGET: {
                    "status": "confirmed",
                    "confirmationLevel": "strong",
                    "sentAt": iso(reset_at - timedelta(minutes=10)),
                }
            },
            "failure_queue": {
                TARGET: {
                    "category": "send_unconfirmed",
                    "reason": "operator reset",
                    "lastAttemptAt": iso(reset_at - timedelta(minutes=20)),
                    "resetAt": iso(reset_at),
                    "lastRunMode": "manual_reset",
                }
            },
        }

        state = streak_state.target_state(account, TARGET, reset_at)

        self.assertEqual(streak_state.STATE_FAILED_RETRYABLE, state["status"])
        self.assertEqual("send_unconfirmed", state["lastErrorCategory"])
        self.assertEqual(iso(reset_at), state["resetAt"])
        self.assertEqual("manual_reset", state["confirmationSource"])

    def test_ordinary_failure_still_does_not_override_strong_history(self):
        account = {
            "targets": [TARGET],
            "message_history": {
                TARGET: {
                    "status": "confirmed",
                    "confirmationLevel": "strong",
                    "sentAt": iso(NOW),
                }
            },
            "failure_queue": {
                TARGET: {
                    "category": "browser_timeout",
                    "reason": "ordinary failure",
                    "lastAttemptAt": iso(NOW + timedelta(minutes=1)),
                }
            },
        }

        state = streak_state.target_state(account, TARGET, NOW + timedelta(minutes=1))

        self.assertEqual(streak_state.STATE_SEND_CONFIRMED, state["status"])

    def test_confirmation_strictly_after_reset_wins_reconciliation(self):
        reset_at = NOW
        confirmation_at = reset_at + timedelta(seconds=1)
        account = {
            "targets": [TARGET],
            "target_states": {
                "nickname:alice": reset_state(
                    reset_at,
                    targetRef="nickname:alice",
                    displayName=TARGET,
                    confirmationSource="manual_reset",
                )
            },
            "message_history": {
                TARGET: {
                    "status": "confirmed",
                    "confirmationLevel": "strong",
                    "sentAt": iso(confirmation_at),
                    "confirmationSource": "protocol_send_receipt",
                }
            },
        }

        state = streak_state.target_state(account, TARGET, confirmation_at)

        self.assertEqual(streak_state.STATE_SEND_CONFIRMED, state["status"])
        self.assertNotIn("resetAt", state)

    def test_web_reset_synchronizes_tombstone_and_manual_source(self):
        account = {
            "targets": [TARGET],
            "message_history": {
                TARGET: {
                    "status": "confirmed",
                    "confirmationLevel": "strong",
                    "confirmationSource": "protocol_send_receipt",
                    "sentAt": iso(NOW - timedelta(minutes=1)),
                }
            },
        }

        self.assertTrue(
            app_helpers.mark_target_unconfirmed(
                account,
                TARGET,
                force=True,
                now=NOW,
            )
        )

        history = account["message_history"][TARGET]
        queue = account["failure_queue"][TARGET]
        state = streak_state.target_state(account, TARGET, NOW)
        self.assertEqual(iso(NOW), history["resetAt"])
        self.assertEqual(iso(NOW), queue["resetAt"])
        self.assertEqual(iso(NOW), state["resetAt"])
        self.assertEqual("manual_reset", history["confirmationSource"])
        self.assertEqual("manual_reset", queue["confirmationSource"])
        self.assertEqual("manual_reset", state["confirmationSource"])


if __name__ == "__main__":
    unittest.main()
