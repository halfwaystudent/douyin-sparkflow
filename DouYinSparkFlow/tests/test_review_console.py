"""Offline review of the recovery console and the single-target retry boundary."""
from contextlib import ExitStack, nullcontext
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
import os
import unittest
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

from fastapi.testclient import TestClient

from core import personal_streak, recovery_queue, send_pause, streak_state
from webui import app as web_app, lite, ops, v3view
from webui.app_helpers import manual_retry_evidence, manual_retry_requires_ack


NOW = datetime(2026, 11, 28, 17, 30, tzinfo=ZoneInfo("Asia/Shanghai"))
TARGET = "Offline friend"
ACK = "acknowledge_unknown_delivery"


def account(*targets):
    return {"unique_id": "1001", "account_ref": "offline-ref", "login_generation": "g1",
            "username": "offline-demo", "targets": list(targets or (TARGET,))}


def unknown(row, *, at=NOW, target=TARGET):
    streak_state.mark_sent_unverified(row, target, run_id="previous", now=at,
                                      detail="pre_enter_outcome_unknown_barrier")
    return row


class RetryFormParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.forms = {}
        self.current = None

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "form" and "/retry-target" in attrs.get("action", ""):
            self.current = {}
        elif tag == "input" and self.current is not None:
            self.current[attrs.get("name")] = attrs

    def handle_endtag(self, tag):
        if tag == "form" and self.current is not None:
            self.forms[self.current["target"]["value"]] = self.current
            self.current = None


class ConsoleReviewTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(patch.dict("os.environ", {
            "SPARKFLOW_TIMEZONE": "Asia/Shanghai",
            "SPARKFLOW_TEMP_ACCOUNT_FAILURE_COOLDOWN_MINUTES": "60",
            "SPARKFLOW_ACCOUNT_FAILURE_PAUSE_AFTER_ATTEMPTS": "2",
        }))
        self.config = {"automaticRecovery": {"enabled": True}}
        self.stack.enter_context(patch.object(recovery_queue, "get_config", return_value=self.config))
        self.stack.enter_context(patch.object(ops, "_normalize_send_window", return_value={"enabled": False}))

    def snapshot(self, row, now=NOW):
        with patch.object(ops, "get_userData", return_value=[deepcopy(row)]), patch.object(ops, "datetime") as clock:
            clock.now.return_value = now
            return ops.get_send_console_snapshot()

    def test_account_uses_persisted_queue_before_and_after_old_fixed_hour(self):
        for planned_delay, age, remaining in [(88, 65, 23), (46, 50, 0)]:
            with self.subTest(planned_delay=planned_delay):
                row = account()
                source = NOW - timedelta(minutes=age)
                row["account_failure"] = {"category": "browser_stage_timeout", "attemptCount": 2,
                                          "lastAttemptAt": source.isoformat(), "reason": "fixture timeout"}
                with patch.object(recovery_queue.random, "randint", return_value=planned_delay):
                    stored = recovery_queue.schedule_account(row, NOW, source, "browser_stage_timeout")
                result = self.snapshot(row)["accounts"][0]
                self.assertEqual(bool(remaining), result["account_paused"])
                self.assertEqual(stored["nextAttemptAt"], result["account_recovery"]["nextAttemptAt"])
                self.assertEqual(remaining * 60, result["account_recovery"]["remainingSeconds"])
                if remaining:
                    target = result["account_blocked_targets"][0]
                    self.assertEqual(remaining * 60, target["cooldownRemainingSeconds"])
                    self.assertEqual(0, target["attemptCount"])
                    self.assertIn("17:53:00", target["skipReason"])
                else:
                    self.assertEqual("elapsed", result["account_recovery"]["state"])
                    self.assertFalse(result["account_blocked_targets"])

    def test_disabled_queue_uses_legacy_cooldown_and_malformed_active_queue_is_unknown(self):
        row = account()
        row["account_failure"] = {"category": "browser_stage_timeout", "attemptCount": 2,
                                  "lastAttemptAt": (NOW - timedelta(minutes=52)).isoformat()}
        row[recovery_queue.ACCOUNT_KEY] = {"nextAttemptAt": "not a date"}
        result = self.snapshot(row)["accounts"][0]
        self.assertEqual("invalid", result["account_recovery"]["state"])
        self.assertEqual(0, result["account_blocked_targets"][0]["cooldownRemainingSeconds"])
        self.config["automaticRecovery"]["enabled"] = False
        result = self.snapshot(row)["accounts"][0]
        self.assertEqual({}, result["account_recovery"])
        self.assertEqual(8 * 60, result["account_blocked_targets"][0]["cooldownRemainingSeconds"])

    def test_expired_plan_cannot_clear_a_newer_account_failure(self):
        row = account()
        source = NOW - timedelta(minutes=95)
        recovery_queue.schedule_account(row, NOW, source, "browser_stage_timeout")
        row["account_failure"] = {"category": "browser_stage_timeout", "attemptCount": 2,
                                  "lastAttemptAt": (NOW - timedelta(minutes=5)).isoformat()}
        result = self.snapshot(row)["accounts"][0]
        self.assertTrue(result["account_paused"])
        self.assertEqual({}, result["account_recovery"])
        self.assertEqual(55 * 60, result["account_blocked_targets"][0]["cooldownRemainingSeconds"])

    def test_old_receipt_does_not_downgrade_a_new_confirmation(self):
        row = account()
        streak_state.mark_send_confirmed(row, TARGET, strategy="browser", run_id="new", now=NOW)
        row["message_history"] = {TARGET: {"sentAt": (NOW - timedelta(minutes=1)).isoformat(),
                                            "status": "sent_receipt_only", "confirmationLevel": "receipt_only"}}
        result = self.snapshot(row)["accounts"][0]
        self.assertEqual([], result["receipt_only_targets"])
        self.assertEqual([TARGET], [item["target"] for item in result["confirmed_targets"]])

    def test_waiting_plan_cannot_hide_a_login_failure(self):
        row = account()
        source = NOW - timedelta(minutes=5)
        recovery_queue.schedule_account(row, NOW, source, "browser_stage_timeout")
        row["account_failure"] = {"category": "login_required", "attemptCount": 2,
                                  "lastAttemptAt": source.isoformat()}
        result = self.snapshot(row)["accounts"][0]
        self.assertEqual({}, result["account_recovery"])
        self.assertIn("重新登录", result["account_blocked_targets"][0]["skipReason"])

    def test_stale_or_malformed_refusal_plan_does_not_advertise_a_retry(self):
        row = account()
        recovery_queue.schedule_target(row, TARGET, NOW, NOW - timedelta(minutes=5), "refusal")
        streak_state.mark_failed(row, TARGET, category="send_rejected", reason="fixture",
                                 retryable=False, now=NOW)
        row["failure_queue"] = {TARGET: {"category": "send_rejected", "lastAttemptAt": NOW.isoformat()}}
        result = self.snapshot(row)["accounts"][0]["failed_targets"][0]
        self.assertNotIn("recovery", result)
        row[recovery_queue.KEY] = {"broken": {"identityRefs": [[]]}}
        result = self.snapshot(row)["accounts"][0]["failed_targets"][0]
        self.assertNotIn("recovery", result)

    def test_history_only_receipt_does_not_suggest_resending(self):
        row = account()
        row["message_history"] = {TARGET: {"sentAt": NOW.isoformat(), "status": "sent_receipt_only",
                                           "confirmationLevel": "receipt_only", "needsVerification": True}}
        result = self.snapshot(row)["accounts"][0]["receipt_only_targets"][0]
        self.assertTrue(result["needsVerification"])
        self.assertIn("核对聊天记录", result["skipReason"])

    def test_receipt_without_history_stays_unconfirmed_on_dashboard(self):
        row = account()
        streak_state.mark_send_confirmed(row, TARGET, strategy="browser", run_id="fixture", now=NOW)
        ref = streak_state.resolve_target_ref(row, TARGET)
        row["target_states"][ref].update(confirmationLevel="receipt_only", needsVerification=True)
        snapshot = self.snapshot(row)
        with patch.object(v3view.personal_streak, "unified_schedule_enabled", return_value=False), \
                patch.object(v3view.tasks, "manual_send_bucket", return_value=None):
            view = v3view.dashboard_view([row], snapshot, {}, False)
        self.assertEqual(0, view["done"])
        item = view["groups"][0]["targetRows"][0]
        self.assertEqual(("已收回执", "warn"), (item["sendLabel"], item["sendCls"]))
        self.assertFalse(item["canRetry"])

    def test_refusal_queue_reports_actual_eligibility_and_budget_or_deadline(self):
        row = account()
        source = NOW - timedelta(minutes=10)
        streak_state.mark_failed(row, TARGET, category="send_rejected", reason="fixture rejection", retryable=False, now=source)
        row["failure_queue"] = {TARGET: {"category": "send_rejected", "lastAttemptAt": source.isoformat()}}
        with patch.object(recovery_queue.random, "randint", return_value=68):
            stored = recovery_queue.schedule_target(row, TARGET, NOW, source, "refusal")
        for config, reason in [({}, ""), ({"refusalMaxAttempts": 0}, "automatic_retry_budget_exhausted"),
                               ({"refusalDeadlineLocal": "18:27"}, "automatic_retry_deadline_exceeded")]:
            with self.subTest(config=config):
                self.config["automaticRecovery"] = {"enabled": True, **config}
                result = self.snapshot(row)["accounts"][0]["failed_targets"][0]
                self.assertEqual("服务端明确拒绝", result["categoryLabel"])
                self.assertEqual(stored["nextAttemptAt"], result["recovery"]["nextAttemptAt"])
                self.assertEqual("18:28:00", result["recovery"]["nextAttemptDisplay"])
                self.assertEqual(reason, result["recovery"]["automaticRetryBlockReason"])
        self.config["automaticRecovery"] = {"enabled": True}
        result = self.snapshot(row, NOW + timedelta(hours=1))["accounts"][0]["failed_targets"][0]
        self.assertIn("等待下一轮调度", result["recovery"]["message"])
        row["refusal_8101_until"] = (NOW + timedelta(hours=3)).isoformat()
        result = self.snapshot(row, NOW + timedelta(hours=1))["accounts"][0]["failed_targets"][0]
        self.assertEqual("blocked", result["recovery"]["state"])
        self.assertIn("暂停", result["recovery"]["message"])

    def test_ledger_day_beats_snapshot_clock_on_opposite_side_of_midnight(self):
        # Same UTC date, different Shanghai calendar days: not today's barrier.
        at = datetime(2026, 11, 28, 15, 58, tzinfo=timezone.utc)
        now = at + timedelta(minutes=5)
        row = unknown(account(), at=at)
        result = self.snapshot(row, now)["accounts"][0]
        self.assertFalse(result["unconfirmed_targets"])
        self.assertFalse(manual_retry_requires_ack(row, TARGET, now))
        # Different UTC dates, same Shanghai calendar day: still today's barrier.
        at = datetime(2026, 11, 28, 23, 58, tzinfo=timezone.utc)
        now = at + timedelta(minutes=5)
        row = unknown(account(), at=at)
        result = self.snapshot(row, now)["accounts"][0]
        self.assertEqual(TARGET, result["unconfirmed_targets"][0]["target"])
        self.assertTrue(manual_retry_requires_ack(row, TARGET, now))

    def test_distinct_outcomes_and_only_unknown_retry_form_requires_checkbox(self):
        row = account("Accepted", "Echo", "Unknown", "Rejected", "Strong")
        at = NOW.isoformat()
        for target in ("Strong", "Accepted"):
            streak_state.mark_send_confirmed(row, target, strategy="browser", run_id=target, now=NOW)
        unknown(row, target="Unknown")
        streak_state.mark_sent_unverified(row, "Echo", run_id="Echo", now=NOW)
        streak_state.mark_failed(row, "Rejected", category="send_rejected", reason="fixture",
                                 run_id="Rejected", retryable=False, now=NOW)
        row["message_history"] = {
            "Accepted": {"sentAt": at, "status": "sent_receipt_only", "confirmationLevel": "receipt_only"},
            "Echo": {"sentAt": at, "status": "sent_unverified", "confirmationLevel": "weak",
                     "confirmationSource": "browser_visible_count_increased"},
        }
        snapshot = self.snapshot(row)
        result = snapshot["accounts"][0]
        self.assertEqual(3, snapshot["summary"]["today_sent_targets"])
        self.assertEqual(1, snapshot["summary"]["today_confirmed_targets"])
        self.assertTrue(result["receipt_only_targets"][0]["needsVerification"])
        for key, target in [("receipt_only_targets", "Accepted"), ("page_echo_targets", "Echo"),
                            ("unconfirmed_targets", "Unknown"), ("failed_targets", "Rejected"),
                            ("confirmed_targets", "Strong")]:
            self.assertEqual([target], [item["target"] for item in result[key]], key)
        with patch("webui.app_helpers.datetime") as clock:
            clock.now.return_value = NOW
            for target, outcome in [("Accepted", "receipt_only"), ("Echo", "page_echo"),
                                    ("Rejected", "rejected"), ("Strong", "confirmed")]:
                self.assertEqual(outcome, manual_retry_evidence(row, target, target)[0])
            self.assertEqual("unknown", manual_retry_evidence(row, "Strong", "other-run")[0])
        html = web_app.templates.env.get_template("send_console.html").render(
            ops={"send_console": snapshot, "task_lock": {}},
            principal={"role": "admin", "username": "offline"}, is_admin=True,
            send_filters={"status": "all", "accounts": [], "query": ""}, csrf_token="fixture",
        )
        self.assertIn("有发送证据", html)
        self.assertIn("服务端已接受", html)
        parser = RetryFormParser()
        parser.feed(html)
        checkbox = parser.forms["Unknown"][ACK]
        self.assertEqual("checkbox", checkbox["type"])
        self.assertIn("required", checkbox)
        self.assertNotIn("checked", checkbox)
        self.assertNotIn(ACK, parser.forms["Rejected"])


class ManualRetryConfirmationTests(unittest.TestCase):
    def post(self, rows, fields=None, *, config=None, valid_csrf=True, role="admin"):
        with (
            patch.dict("os.environ", {"SPARKFLOW_TIMEZONE": "Asia/Shanghai"}),
            patch("webui.app_helpers.datetime") as clock,
            patch.object(web_app, "current_principal", return_value={
                "role": role, "username": "offline", "account_refs": ["offline-ref"],
            }),
            patch.object(web_app, "validate_csrf", return_value=valid_csrf),
            patch.object(web_app, "ensure_account_refs", side_effect=lambda values: (values, False)),
            patch.object(web_app, "get_userData", side_effect=([deepcopy(row)] for row in rows)),
            patch.object(web_app, "task_run_lock_status", return_value={"running": False}),
            patch.object(web_app, "task_run_lock", side_effect=lambda: nullcontext()) as lock,
            patch.object(web_app, "get_config", return_value=config or {"useProtocolSender": False}),
            patch.object(web_app, "run_browser_tasks", new=AsyncMock()) as browser,
            patch.object(web_app, "run_protocol_tasks", new=AsyncMock()) as protocol,
            patch.object(web_app, "_append_streak_run_report") as report,
        ):
            clock.now.return_value = NOW
            response = TestClient(web_app.app).post(
                "/accounts/1001/retry-target",
                data={"csrf_token": "demo", "target": TARGET, "account_ref": "offline-ref",
                      "login_generation": "g1", **(fields or {})}, follow_redirects=False,
            )
        return response, browser, protocol, report, lock

    def test_unknown_requires_explicit_single_checkbox_value_no_dispatch_otherwise(self):
        row = unknown(account())
        for fields in [{}, {ACK: "no"}, {ACK: "true"}, {ACK: ["yes", "yes"]}]:
            with self.subTest(fields=fields):
                response, browser, protocol, report, lock = self.post([row], fields)
                self.assertEqual(303, response.status_code)
                browser.assert_not_awaited()
                protocol.assert_not_awaited()
                report.assert_not_called()
                lock.assert_not_called()
                self.assertEqual("/ops/send-console", response.headers["location"])

    def test_fresh_state_under_lock_can_require_confirmation(self):
        response, browser, protocol, report, lock = self.post([account(), unknown(account())])
        self.assertEqual(303, response.status_code)
        lock.assert_called_once()
        browser.assert_not_awaited()
        protocol.assert_not_awaited()
        report.assert_not_called()
        self.assertEqual("/ops/send-console", response.headers["location"])

    def test_ack_preserves_single_target_original_sender_channel_and_security_checks(self):
        row = unknown(account(TARGET, "Untouched"))
        for protocol_enabled in (False, True):
            with self.subTest(protocol_enabled=protocol_enabled):
                result = self.post([row] * 4, {ACK: "yes"}, config={"useProtocolSender": protocol_enabled})
                response, browser, protocol, report, _ = result
                self.assertEqual(303, response.status_code)
                chosen, other = (protocol, browser) if protocol_enabled else (browser, protocol)
                chosen.assert_awaited_once()
                other.assert_not_awaited()
                self.assertEqual([TARGET], chosen.await_args.args[1][0]["targets"])
                self.assertTrue(chosen.await_args.kwargs["allow_retry"])
                report.assert_called_once()
        for fields, csrf, status in [({ACK: "yes"}, False, 403),
                                     ({ACK: "yes", "login_generation": "stale"}, True, 409)]:
            response, browser, protocol, report, _ = self.post([row], fields, valid_csrf=csrf)
            self.assertEqual(status, response.status_code)
            browser.assert_not_awaited()
            protocol.assert_not_awaited()
            report.assert_not_called()

    def test_dry_run_and_new_platform_risk_under_lock_block_both_channels(self):
        for protocol_enabled in (False, True):
            for field in (None, "platform_risk_until", "refusal_8101_until"):
                with self.subTest(protocol=protocol_enabled, field=field):
                    fresh = account()
                    if field:
                        fresh[field] = "2099-01-01T00:00:00+00:00"
                    config = {"protocolDryRun": not field, "useProtocolSender": protocol_enabled}
                    response, browser, protocol, report, lock = self.post(
                        [account(), fresh, fresh, fresh], {ACK: "yes"}, config=config
                    )
                    self.assertEqual(303, response.status_code)
                    self.assertEqual(lock.called, bool(field))
                    browser.assert_not_awaited()
                    protocol.assert_not_awaited()
                    report.assert_not_called()

    def test_known_refusal_requires_no_unknown_confirmation(self):
        row = account()
        streak_state.mark_failed(row, TARGET, category="send_rejected", reason="fixture", retryable=False, now=NOW)
        response, browser, protocol, _, _ = self.post([row] * 4)
        self.assertEqual(303, response.status_code)
        browser.assert_awaited_once()
        protocol.assert_not_awaited()


class LiteScheduleTests(unittest.TestCase):
    def setUp(self):
        self.row = account()
        self.row["cookies"] = [{"name": "sessionid", "value": "offline-fixture"}]
        self.row[streak_state.TARGET_UID_BINDINGS_KEY] = {TARGET: {"uid": "20001"}}
        self.snapshot = {"accounts": [{"account_ref": "offline-ref", "pending_targets": [{"target": TARGET}]}]}
        self.config = {"useProtocolSender": False, "scheduleTimezone": "Asia/Shanghai"}
        self.fields = {
            "ajax": "1", "lite_origin": "home", "recipient_stamp": lite.binding_stamp(self.row, TARGET),
            "send_day": datetime.now(ZoneInfo("Asia/Shanghai")).date().isoformat(),
        }
        self.assertTrue(self.fields["recipient_stamp"])
        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.object(personal_streak, "account_groups", return_value=[(self.config, [self.row])]))
        stack.enter_context(patch.object(send_pause, "should_pause_sending", return_value=False))

    def post(self, role="admin", fresh=None, **fields):
        return ManualRetryConfirmationTests().post(
            [self.row] + [fresh or self.row] * 3, {**self.fields, **fields}, config=self.config, role=role,
        )

    def test_disabled_schedule_explains_configuration_without_dispatch(self):
        for role, hint in [("admin", "SPARKFLOW_UNIFIED_SCHEDULE=1"), ("user", "联系管理员")]:
            with self.subTest(role=role), patch.dict("os.environ", {"SPARKFLOW_UNIFIED_SCHEDULE": "0"}):
                response, browser, protocol, report, _ = self.post(role)
                self.assertEqual(409, response.status_code)
                result = response.json()
                self.assertIn(hint, result["message"])
                self.assertNotIn("绑定", result["message"])
                self.assertFalse(result["canRetry"])
                if role == "user":
                    self.assertNotIn("SPARKFLOW_", result["message"])
                browser.assert_not_awaited()
                protocol.assert_not_awaited()
                report.assert_not_called()

    def test_disabled_schedule_disables_inline_send_but_keeps_bulk_form(self):
        with patch.dict(os.environ):
            os.environ.pop("SPARKFLOW_UNIFIED_SCHEDULE", None)
            view = v3view.dashboard_view([self.row], self.snapshot, self.config, False)
            rows = lite.records([self.row], self.snapshot, self.config, False)
            admin_view = v3view.dashboard_view([self.row], self.snapshot, self.config, False, is_admin=True)
            admin_rows = lite.records([self.row], self.snapshot, self.config, False, is_admin=True)
        html = web_app.templates.env.get_template("dashboard.html").render(
            today_view=view, accounts=[self.row], ops={"send_console": self.snapshot, "task_lock": {}},
            principal={"username": "demo", "role": "user"}, is_admin=False, csrf_token="fixture",
        )
        self.assertNotIn("/retry-target", html)
        self.assertIn("/ops/run-unsent", html)
        self.assertIn("联系管理员", html)
        self.assertNotIn("可手动单发", html)
        self.assertIn("统一调度", rows[0]["items_list"][0]["reason"])
        self.assertIn("SPARKFLOW_UNIFIED_SCHEDULE=1", admin_view["singleSendNotice"])
        self.assertIn("SPARKFLOW_UNIFIED_SCHEDULE=1", admin_rows[0]["items_list"][0]["reason"])
        self.assertNotIn("SPARKFLOW_", html)

    def test_stale_login_is_distinct_from_disabled_schedule_before_and_under_lock(self):
        with patch.dict("os.environ", {"SPARKFLOW_UNIFIED_SCHEDULE": "0"}):
            for change in ({"login_generation": "g0"}, {"fresh": dict(self.row, login_generation="g2")}):
                with self.subTest(change=tuple(change)):
                    response, browser, protocol, _, _ = self.post(**change)
                    self.assertEqual(409, response.status_code)
                    self.assertIn("登录", response.json()["message"])
                    self.assertFalse(response.json()["canRetry"])
                    browser.assert_not_awaited()
                    protocol.assert_not_awaited()

    def test_enabled_schedule_distinguishes_unbound_changed_and_expired_targets(self):
        with patch.dict("os.environ", {"SPARKFLOW_UNIFIED_SCHEDULE": "1"}):
            for change, hint in [
                ({"fresh": account()}, "先绑定"),
                ({"recipient_stamp": "obsolete"}, "绑定已变化"),
                ({"fresh": dict(self.row, targets=[])}, "目标已移除"),
                ({"send_day": "2000-01-01"}, "日期"),
            ]:
                with self.subTest(hint=hint):
                    response, browser, protocol, _, _ = self.post(**change)
                    self.assertIn(hint, response.json()["message"])
                    browser.assert_not_awaited()
                    protocol.assert_not_awaited()

    def test_enabled_schedule_accepts_current_stamp_but_never_repeats_a_confirmed_send(self):
        with patch.dict("os.environ", {"SPARKFLOW_UNIFIED_SCHEDULE": "1"}):
            view = v3view.dashboard_view([self.row], self.snapshot, self.config, False)
            item = view["groups"][0]["targetRows"][0]
            self.assertTrue(item["canRetry"])
            response, browser, protocol, _, _ = self.post(recipient_stamp=item["stamp"], send_day=item["day"])
            self.assertEqual(200, response.status_code)
            browser.assert_awaited_once()
            protocol.assert_not_awaited()
            sent = deepcopy(self.row)
            streak_state.mark_send_confirmed(sent, TARGET, strategy="browser", run_id="offline",
                                              now=datetime.now(ZoneInfo("Asia/Shanghai")))
            response, browser, protocol, _, _ = self.post(fresh=sent)
            self.assertFalse(response.json()["canRetry"])
            self.assertIn("已处理", response.json()["message"])
            browser.assert_not_awaited()
            protocol.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
