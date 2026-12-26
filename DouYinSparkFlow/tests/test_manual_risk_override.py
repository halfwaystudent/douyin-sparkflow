import unittest
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from unittest.mock import patch

from core import streak_state, unified_schedule, tasks


def base_account():
    return {
        "account_ref": "ref-risk-unit",
        "unique_id": "123456789012",
        "enabled": True,
        "username": "测试风控号",
        "login_generation": "gen-risk-1",
        "targets": ["好友甲"],
        "friends_cache": ["好友甲"],
    }


class ManualRiskOverrideTests(unittest.TestCase):
    def test_8101_pauses_account_auto_until_midnight_and_manual_override_bypasses_only_risk(self):
        acc = base_account()
        now = datetime.now(timezone.utc)
        streak_state.pause_for_refusal_8101(acc, {}, now)
        self.assertTrue(streak_state.refusal_8101_active(acc, now))
        expiry = datetime.fromisoformat(acc["refusal_8101_until"])
        self.assertFalse(streak_state.refusal_8101_active(acc, expiry + timedelta(seconds=1)))

        local_now = now.astimezone(ZoneInfo("Asia/Shanghai"))
        self.assertEqual(streak_state.preflight_account(acc, now).get("category"), "platform_risk_8101")
        self.assertEqual(unified_schedule._account_block(acc, local_now.date(), local_now), "platform_risk")
        self.assertEqual(tasks.manual_send_bucket(acc, "好友甲", local_now), "blocked")
        self.assertEqual(tasks._browser_prelaunch_targets(acc, ["好友甲"], False), [])

        token = streak_state.MANUAL_RISK_RETRY.set(True)
        try:
            self.assertNotEqual(tasks.manual_send_bucket(acc, "好友甲", local_now), "blocked")
            self.assertIn("好友甲", tasks._browser_prelaunch_targets(acc, ["好友甲"], True))
        finally:
            streak_state.MANUAL_RISK_RETRY.reset(token)
        self.assertEqual(tasks.manual_send_bucket(acc, "好友甲", local_now), "blocked")

    def test_8610_auto_still_paused_manual_login_generation_gate_only_opens_in_context(self):
        acc = base_account()
        now = datetime.now(timezone.utc)
        streak_state.pause_for_platform_risk(acc, {}, now)
        local_now = now.astimezone(ZoneInfo("Asia/Shanghai"))
        self.assertTrue(streak_state.platform_risk_active(acc, now))
        self.assertEqual(unified_schedule._account_block(acc, local_now.date(), local_now), "platform_risk")
        self.assertEqual(tasks.manual_send_bucket(acc, "好友甲", local_now), "blocked")
        self.assertEqual(tasks._browser_prelaunch_targets(acc, ["好友甲"], False), [])

        with patch.object(tasks, "get_userData", return_value=[acc]), \
             patch.object(tasks.session_check, "current_sender", return_value=True):
            self.assertFalse(tasks._browser_login_generation_current(acc))
            token = streak_state.MANUAL_RISK_RETRY.set(True)
            try:
                self.assertTrue(tasks._browser_login_generation_current(acc))
            finally:
                streak_state.MANUAL_RISK_RETRY.reset(token)
            self.assertFalse(tasks._browser_login_generation_current(acc))

    def test_non_risk_account_block_still_blocks_manual_override(self):
        acc = base_account()
        now = datetime.now(timezone.utc)
        streak_state.pause_for_platform_risk(acc, {}, now)
        # Simulate login_required preflight on top of risk pause -> manual override must NOT bypass login block
        acc["account_failure"] = {"category": "login_required", "lastAttemptAt": now.isoformat(), "reason": "login_required"}
        acc["login_required"] = True
        local_now = now.astimezone(ZoneInfo("Asia/Shanghai"))
        token = streak_state.MANUAL_RISK_RETRY.set(True)
        try:
            self.assertEqual(tasks.manual_send_bucket(acc, "好友甲", local_now), "blocked")
        finally:
            streak_state.MANUAL_RISK_RETRY.reset(token)

    def test_8101_receipt_structure_detection(self):
        r8101 = {"call": "message_send", "ok": True, "httpStatus": 200,
                 "rejection": {"key": "status_code", "value": 8101}}
        self.assertTrue(streak_state.platform_8101_refusal(r8101))
        self.assertFalse(streak_state.platform_refusal(r8101))
        r8610 = {"call": "message_send", "ok": False,
                 "rejection": {"key": "status_code", "value": 8610}}
        self.assertTrue(streak_state.platform_refusal(r8610))
        self.assertFalse(streak_state.platform_8101_refusal(r8610))


if __name__ == "__main__":
    unittest.main()
