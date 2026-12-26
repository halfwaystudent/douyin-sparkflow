from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from pathlib import Path

from core import receipt_recheck


NOW = datetime(2026, 12, 3, 0, 0, tzinfo=timezone.utc)
SENT = (NOW - timedelta(seconds=1)).isoformat(timespec="seconds")
TARGET = "Alice"
REF = "sec:alice-sec"


def account_fixture():
    return {
        "account_ref": "acc-demo",
        "unique_id": "10001",
        "username": "owner",
        "login_generation": "login-gen-1",
        "targets": [TARGET],
        "target_uid_bindings": {
            TARGET: {"uid": "alice-peer", "secUid": "alice-sec"}
        },
        "target_refs": {TARGET: REF},
        "message_history": {
            TARGET: {
                "status": "sent_receipt_only",
                "confirmationLevel": "receipt_only",
                "sentAt": SENT,
                "message": "must stay unchanged",
                "serverReceipt": {"accepted": True, "secret": "raw"},
                "needsVerification": True,
            }
        },
        "target_states": {
            REF: {
                "targetRef": REF,
                "status": "sent_unverified",
                "sentAt": SENT,
                "needsVerification": True,
            }
        },
    }


def write_users(path: Path, accounts):
    path.write_text(json.dumps(accounts, ensure_ascii=False), encoding="utf-8")


def read_users(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def enqueue_fixture(account=None, **kwargs):
    account = account or account_fixture()
    job = receipt_recheck.enqueue_on_receipt_only(
        account,
        TARGET,
        now=NOW,
        delay_seconds=kwargs.pop("delay_seconds", 60),
        baseline_created_ms=int((NOW - timedelta(seconds=3)).timestamp() * 1000),
        baseline_client_id="a" * 64,
        dispatch_ms=int(NOW.timestamp() * 1000),
        receipt_client_fingerprint="b" * 64,
        receipt_server_fingerprint="c" * 64,
        **kwargs,
    )
    return account, job


class QueuePrivacyAndDelayTests(unittest.TestCase):
    def test_enqueue_is_minimized_and_writes_cas_markers(self):
        account, job = enqueue_fixture()
        self.assertIsNotNone(job)
        self.assertEqual(NOW + timedelta(seconds=60), datetime.fromisoformat(job["dueAt"]))
        self.assertEqual(60, (datetime.fromisoformat(job["dueAt"]) - NOW).total_seconds())
        serialized = json.dumps(job, ensure_ascii=False)
        for forbidden in (
            TARGET,
            REF,
            "must stay unchanged",
            "raw",
            "cookie",
            "token",
            "conversationId",
            "serverReceipt",
        ):
            self.assertNotIn(forbidden, serialized)
        for key, raw in (
            ("baselineClientFingerprint", "a" * 64),
            ("receiptClientFingerprint", "b" * 64),
            ("receiptServerFingerprint", "c" * 64),
        ):
            self.assertRegex(job[key], r"^[0-9a-f]{64}$")
            self.assertNotEqual(raw, job[key])
            self.assertNotIn(raw, serialized)
        self.assertIn("expiresAt", job)
        self.assertNotIn("messageLength", job)
        attempt = job["attemptId"]
        self.assertEqual(attempt, account["message_history"][TARGET]["receiptRecheckAttemptId"])
        self.assertEqual(attempt, account["target_states"][REF]["receiptRecheckAttemptId"])
        self.assertEqual(job["dueAt"], account["message_history"][TARGET]["delayedVerificationDueAt"])

    def test_random_delay_is_always_60_through_120(self):
        seen = set()
        for index in range(200):
            account = account_fixture()
            account["account_ref"] += str(index)
            job = receipt_recheck.enqueue_on_receipt_only(account, TARGET, now=NOW)
            delay = int((datetime.fromisoformat(job["dueAt"]) - NOW).total_seconds())
            self.assertGreaterEqual(delay, 60)
            self.assertLessEqual(delay, 120)
            seen.add(delay)
        self.assertGreater(len(seen), 1)

    def test_out_of_range_delay_is_rejected(self):
        for value in (59, 121):
            account = account_fixture()
            self.assertIsNone(
                receipt_recheck.enqueue_on_receipt_only(
                    account, TARGET, now=NOW, delay_seconds=value
                )
            )
            self.assertNotIn(receipt_recheck.QUEUE_KEY, account)

    def test_friend_and_group_require_stable_bindings(self):
        account = account_fixture()
        account["target_uid_bindings"].clear()
        self.assertIsNone(
            receipt_recheck.enqueue_on_receipt_only(
                account, TARGET, now=NOW, delay_seconds=60
            )
        )
        group = account_fixture()
        group_target = "群聊：Team"
        group["targets"] = [group_target]
        group["message_history"] = {
            group_target: {
                "status": "sent_receipt_only",
                "confirmationLevel": "receipt_only",
                "sentAt": SENT,
            }
        }
        group["target_states"] = {
            "nickname:group": {
                "targetRef": "nickname:group",
                "status": "sent_unverified",
                "sentAt": SENT,
            }
        }
        self.assertIsNone(
            receipt_recheck.enqueue_on_receipt_only(
                group, group_target, now=NOW, delay_seconds=60
            )
        )


class ClaimAndOneShotTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / "users.json"

    def tearDown(self):
        self.temp.cleanup()

    def due_file(self):
        account, _job = enqueue_fixture(delay_seconds=60)
        write_users(self.path, [account])

    def test_claim_is_competitive_and_single_owner(self):
        self.due_file()
        due = NOW + timedelta(seconds=61)

        async def run():
            return await asyncio.gather(
                *[
                    asyncio.to_thread(
                        receipt_recheck.claim_due_job,
                        path=self.path,
                        now=due,
                        lease_seconds=45,
                    )
                    for _ in range(8)
                ]
            )

        claims = asyncio.run(run())
        self.assertEqual(1, sum(item is not None for item in claims))
        stored = next(iter(read_users(self.path)[0][receipt_recheck.QUEUE_KEY].values()))
        self.assertEqual("leased", stored["status"])
        self.assertEqual(1, stored["claimCount"])

    def test_pre_start_crash_requeues_once_then_terminal(self):
        self.due_file()
        claim = receipt_recheck.claim_due_job(
            path=self.path, now=NOW + timedelta(seconds=61), lease_seconds=1
        )
        self.assertTrue(receipt_recheck.requeue_job(claim, now=NOW + timedelta(seconds=61)))
        second = receipt_recheck.claim_due_job(
            path=self.path, now=NOW + timedelta(seconds=62), lease_seconds=2
        )
        self.assertIsNotNone(second)
        self.assertFalse(receipt_recheck.requeue_job(second, now=NOW + timedelta(seconds=63)))
        stored = read_users(self.path)[0][receipt_recheck.QUEUE_KEY][second.attempt_id]
        self.assertEqual("bypassed", stored["status"])

    def test_expired_pending_job_is_bypassed_not_claimed(self):
        self.due_file()
        account = read_users(self.path)[0]
        job = next(iter(account[receipt_recheck.QUEUE_KEY].values()))
        expired_at = datetime.fromisoformat(job["expiresAt"]) + timedelta(seconds=1)
        self.assertIsNone(receipt_recheck.claim_due_job(path=self.path, now=expired_at))
        stored = next(iter(read_users(self.path)[0][receipt_recheck.QUEUE_KEY].values()))
        self.assertEqual("bypassed", stored["status"])
        self.assertEqual("expired", stored["reason"])

    def test_started_failure_is_terminal_not_requeued(self):
        self.due_file()

        async def worker(claim):
            self.assertTrue(await claim.start(now=NOW + timedelta(seconds=62)))
            return {"status": "bypassed", "reason": "account_busy"}

        dispatcher = receipt_recheck.ReceiptRecheckDispatcher(
            self.path,
            worker=worker,
            clock=lambda: NOW + timedelta(seconds=61),
            lease_seconds=45,
        )
        result = asyncio.run(dispatcher.tick())
        self.assertEqual("bypassed", result["status"])
        stored = read_users(self.path)[0][receipt_recheck.QUEUE_KEY][result["attemptId"]]
        self.assertEqual("bypassed", stored["status"])
        self.assertEqual(0, stored["recoveryCount"])


class ReadOnlyPolicyTests(unittest.TestCase):
    def test_safe_methods_allowed_except_explicit_actions(self):
        allowed = receipt_recheck.receipt_recheck_request_allowed
        self.assertTrue(allowed("GET", "https://creator.douyin.com/static/app.js"))
        self.assertTrue(allowed("HEAD", "https://creator.douyin.com/favicon.ico"))
        self.assertTrue(allowed("OPTIONS", "https://creator.douyin.com/api"))
        for method, url in (
            ("GET", "https://imapi.douyin.com/v1/message/send"),
            ("POST", "https://imapi.douyin.com/v1/message/send"),
            ("GET", "https://imapi.douyin.com/v1/message/mark_read"),
            ("POST", "https://creator.douyin.com/aweme/v1/im/consistency/action/report"),
            ("DELETE", "https://creator.douyin.com/anything"),
        ):
            self.assertFalse(allowed(method, url))
        self.assertTrue(
            allowed(
                "POST", "https://imapi.douyin.com/v1/message/get_user_message"
            )
        )
        self.assertFalse(allowed("POST", "https://example.test/unknown"))

    def test_evaluator_is_metadata_only(self):
        script = receipt_recheck.OWN_MESSAGE_METADATA_EVALUATOR
        for forbidden in ("innerText", "textContent", ".text", "innerHTML"):
            self.assertNotIn(forbidden, script)
        self.assertIn("memoizedProps", script)
        self.assertIn("isFromMe", script)
        self.assertIn("createdMs", script)
        self.assertIn("clientId", script)
        self.assertIn("serverId", script)
        self.assertIn("componentsRightPanelwrapper", script)
        self.assertIn("panels.length !== 1", script)


class MetadataMatchingTests(unittest.TestCase):
    def test_matches_unique_receipt_fingerprint_and_time(self):
        account, job = enqueue_fixture()
        observations = [
            {
                "createdMs": job["dispatchMs"] + 1000,
                "clientIdPresent": True,
                "clientIdDigest": job["receiptClientFingerprint"],
                "serverIdPresent": False,
            }
        ]
        matched = receipt_recheck.match_own_message_metadata(
            job, observations, account=account
        )
        self.assertEqual("receipt_id", matched["matchBasis"])
        self.assertEqual(job["dispatchMs"] + 1000, matched["matchedCreatedMs"])

    def test_rejects_baseline_duplicate_ambiguous_or_wrong_id(self):
        account, job = enqueue_fixture()
        base = {
            "createdMs": job["dispatchMs"] + 1000,
            "clientIdDigest": job["receiptClientFingerprint"],
        }
        self.assertIsNone(
            receipt_recheck.match_own_message_metadata(
                job, [dict(base, createdMs=job["baselineCreatedMs"])], account=account
            )
        )
        self.assertIsNone(
            receipt_recheck.match_own_message_metadata(job, [base, dict(base)], account=account)
        )
        self.assertIsNone(
            receipt_recheck.match_own_message_metadata(
                job,
                [dict(base, clientIdDigest="d" * 64)],
                account=account,
            )
        )


class CasTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / "users.json"

    def tearDown(self):
        self.temp.cleanup()

    def claim(self):
        account, _job = enqueue_fixture(delay_seconds=60)
        write_users(self.path, [account])
        claim = receipt_recheck.claim_due_job(
            path=self.path, now=NOW + timedelta(seconds=61), lease_seconds=45
        )
        self.assertIsNotNone(claim)
        return claim

    def test_cas_success_preserves_original_send_evidence(self):
        claim = self.claim()
        original = deepcopy(read_users(self.path)[0]["message_history"][TARGET])
        self.assertTrue(
            receipt_recheck.confirm_job_cas(
                claim,
                {
                    "matchedCreatedMs": int(NOW.timestamp() * 1000),
                    "matchBasis": "receipt_id",
                    "clientIdPresent": True,
                    "clientIdDigest": claim.job["receiptClientFingerprint"],
                },
                now=NOW + timedelta(seconds=65),
            )
        )
        account = read_users(self.path)[0]
        history = account["message_history"][TARGET]
        state = account["target_states"][REF]
        self.assertEqual(original["sentAt"], history["sentAt"])
        self.assertEqual(original["message"], history["message"])
        self.assertEqual(original["serverReceipt"], history["serverReceipt"])
        self.assertEqual("confirmed", history["status"])
        self.assertEqual("send_confirmed", state["status"])
        for row in (history, state):
            self.assertEqual(receipt_recheck.SOURCE, row["confirmationSource"])
            self.assertFalse(row["needsVerification"])
            self.assertIn("confirmedAt", row)

    def test_empty_evidence_expired_lease_and_binding_changes_block_cas(self):
        claim = self.claim()
        self.assertFalse(
            receipt_recheck.confirm_job_cas(
                claim, {}, now=NOW + timedelta(seconds=62)
            )
        )

        claim = self.claim()
        valid = {
            "matchedCreatedMs": int(NOW.timestamp() * 1000),
            "matchBasis": "receipt_id",
            "clientIdDigest": claim.job["receiptClientFingerprint"],
        }
        self.assertFalse(
            receipt_recheck.confirm_job_cas(
                claim, valid, now=NOW + timedelta(seconds=200)
            )
        )

        for mutation in ("deleted", "rebound"):
            claim = self.claim()
            accounts = read_users(self.path)
            if mutation == "deleted":
                accounts[0]["targets"] = []
            else:
                accounts[0]["target_uid_bindings"][TARGET] = {
                    "uid": "other-peer",
                    "secUid": "other-sec",
                }
            write_users(self.path, accounts)
            self.assertFalse(
                receipt_recheck.confirm_job_cas(
                    claim, valid | {"clientIdDigest": claim.job["receiptClientFingerprint"]},
                    now=NOW + timedelta(seconds=62),
                )
            )

    def test_login_generation_or_history_race_blocks_cas(self):
        for mutation in ("login", "history"):
            claim = self.claim()
            accounts = read_users(self.path)
            if mutation == "login":
                accounts[0]["login_generation"] = "new-login"
            else:
                accounts[0]["message_history"][TARGET]["sentAt"] = NOW.isoformat()
            write_users(self.path, accounts)
            self.assertFalse(
                receipt_recheck.confirm_job_cas(claim, {}, now=NOW + timedelta(seconds=65))
            )
            history = read_users(self.path)[0]["message_history"][TARGET]
            self.assertNotEqual("confirmed", history["status"])

    def test_manual_reset_blocks_cas_and_failure_keeps_receipt_only(self):
        claim = self.claim()
        accounts = read_users(self.path)
        accounts[0]["message_history"][TARGET]["resetAt"] = NOW.isoformat()
        write_users(self.path, accounts)
        self.assertFalse(receipt_recheck.confirm_job_cas(claim, {}, now=NOW))
        self.assertTrue(receipt_recheck.bypass_job(claim, "cas_conflict", now=NOW))
        account = read_users(self.path)[0]
        history = account["message_history"][TARGET]
        state = account["target_states"][REF]
        self.assertEqual("sent_receipt_only", history["status"])
        self.assertEqual("sent_unverified", state["status"])
        self.assertTrue(history["needsVerification"])
        self.assertTrue(state["needsVerification"])


if __name__ == "__main__":
    unittest.main()
