import re
import unittest
from pathlib import Path
from unittest.mock import patch

from webui import app as app_module, v3view


def _account_row(**overrides):
    row = {
        "unique_id": "1001",
        "username": "demo",
        "state": "healthy",
        "total_targets": 8,
        "confirmed_targets": [],
        "page_echo_targets": [],
        "page_echo_count": 0,
        "receipt_only_targets": [],
        "receipt_only_count": 0,
        "unconfirmed_targets": [],
        "legacy_unverified_targets": [],
        "failed_targets": [],
        "pending_targets": [],
        "unprocessed_targets": [],
        "account_blocked_targets": [],
        "attention_count": 0,
        "pending_count": 0,
        "last_confirmed_at": "",
        "last_confirmed_display": "",
        "account_failure": {},
        "account_failure_pause_after": 2,
        "account_paused": False,
        "account_health": {},
        "warnings": [],
        "failure_queue": {},
        "friend_index_meta": {},
        "friend_index_count": 0,
        "orphan_history_records": [],
        "orphan_failure_records": [],
        "last_failure_reason": "",
        "last_unconfirmed_reason": "",
    }
    row.update(overrides)
    return row


def _summary(**overrides):
    summary = {
        "total_targets": 0,
        "enabled_accounts": 1,
        "today_confirmed_targets": 0,
        "today_page_echo_targets": 0,
        "today_receipt_only_targets": 0,
        "today_unconfirmed_targets": 0,
        "today_failed_targets": 0,
        "today_account_blocked_targets": 0,
        "today_account_paused": 0,
        "today_attention_targets": 0,
        "today_warning_count": 0,
        "today_pending_targets": 0,
        "today_unprocessed_targets": 0,
        "today_remaining_targets": 0,
        "today_legacy_unverified_targets": 0,
        "today_page_echo_targets": 0,
        "last_confirmed_at": "",
        "last_confirmed_display": "",
        "all_confirmed": False,
    }
    summary.update(overrides)
    return summary


class DashboardProgressRenderingTests(unittest.TestCase):
    """The dashboard tracks confirmations. Send details also count weaker evidence."""

    def setUp(self):
        self._original_window_state = app_module.templates.env.globals.get(
            "schedule_window_state"
        )

        def restore():
            app_module.templates.env.globals["schedule_window_state"] = (
                self._original_window_state
            )

        self.addCleanup(restore)

    def _render(self, summary, accounts, template="dashboard.html", **ops_overrides):
        ops = {
            "send_console": {
                "summary": summary,
                "accounts": accounts,
                "nowDisplay": "2026-09-19 12:00",
            },
            "task_lock": {"running": False, "stale": False, "ageSeconds": 0},
            "schedule": {"nextTriggerDisplay": "18:00", "label": "10:00-18:00/20m"},
            "schedule_alignment": {
                "windowEnabled": True,
                "configLabel": "10:00-18:00",
                "fixedLabel": "",
                "detail": "cron 与配置一致",
                "aligned": True,
                "missingTriggers": False,
                "lines": ["*/20 10-17 * * *"],
            },
            "recent_triggers": ["[AUTO_TRIGGER] 2026-09-19T12:40:09+08:00 scheduled send start"],
            "daily_schedule": "10:00-18:00/20m",
        }
        ops.update(ops_overrides)
        context = {
            "flash": None,
            "accounts": [],
            "runtime_config": {
                "messageTemplate": "🤩今日火花+1",
                "sendStrategy": {
                    "messageVariants": ["今天也来冒个泡"],
                    "shuffleTargets": True,
                    "messageIntervalSecondsMin": 45,
                    "messageIntervalSecondsMax": 150,
                },
            },
            "ops": ops,
            "principal": {"role": "admin", "username": "admin"},
            "is_admin": True,
            "web_users": [],
            "all_accounts": [],
            "app_settings": {
                "compose_root": "/opt/douyin-sparkflow",
                "ops_log_file": "/app/logs/douyin-sparkflow.log",
                "proxy_refresh_script": "./refresh_proxy.sh",
                "login_desktop_api_url": "http://login-desktop:18090",
                "douyin_network_mode": "direct",
                "douyin_proxy_url": "http://proxy:7890",
                "ui_port": 8787,
            },
            "csrf_token": "test",
        }
        if template == "dashboard.html":
            # Build the same today_view that the homepage route supplies.
            with patch.object(v3view.personal_streak, "unified_schedule_enabled", return_value=False), \
                    patch.object(v3view.tasks, "manual_send_bucket", return_value=None):
                context["today_view"] = v3view.dashboard_view(
                    accounts, ops["send_console"], context["runtime_config"], False
                )
        if template == "send_console.html":
            context["send_filters"] = {"status": "all", "accounts": [], "query": ""}
        return app_module.templates.env.get_template(template).render(context)

    def test_all_page_echo_sends_are_evidence_but_do_not_complete_the_day(self):
        summary = _summary(
            total_targets=11,
            enabled_accounts=3,
            today_confirmed_targets=0,
            today_page_echo_targets=11,
        )
        account = _account_row(
            total_targets=8,
            page_echo_count=8,
            page_echo_targets=[{"status": "sent_page_echo"}] * 8,
        )

        html = self._render(summary, [account])

        self.assertIn('data-score>0 / 11<', html)
        self.assertIn("已确认 0/8", html)
        self.assertIn("11 个目标待确认", html)
        self.assertNotIn("今日发送均已确认", html)
        detail = self._render(summary, [account], template="send_console.html")
        self.assertIn('data-overview-value="sentTotal">11<', detail)
        self.assertIn('data-overview-value="pageEcho">11<', detail)
        self.assertIn('data-overview-value="receiptOnly">0<', detail)

    def test_mixed_evidence_separates_confirmations_from_receipts(self):
        summary = _summary(
            total_targets=10,
            today_confirmed_targets=2,
            today_page_echo_targets=3,
            today_receipt_only_targets=1,
        )
        account = _account_row(
            total_targets=10,
            confirmed_targets=[{"status": "sent"}] * 2,
            page_echo_count=3,
            page_echo_targets=[{"status": "sent_page_echo"}] * 3,
            receipt_only_count=1,
            receipt_only_targets=[{"status": "sent_receipt_only"}],
        )

        html = self._render(summary, [account])

        self.assertIn("width: 20.0%", html)
        self.assertIn('data-score>2 / 10<', html)
        self.assertIn("已确认 2/10", html)
        detail = self._render(summary, [account], template="send_console.html")
        self.assertIn('data-overview-value="sentTotal">6<', detail)
        self.assertIn('data-overview-value="pageEcho">3<', detail)
        self.assertIn('data-overview-value="receiptOnly">1<', detail)
        self.assertIn('data-overview-value="confirmed">2<', detail)

    def test_strong_only_keeps_the_original_single_segment(self):
        summary = _summary(
            total_targets=8,
            today_confirmed_targets=8,
        )
        account = _account_row(
            total_targets=8,
            confirmed_targets=[{"status": "sent"}] * 8,
        )

        html = self._render(summary, [account])

        self.assertIn("width: 100.0%", html)
        self.assertIn("今日发送均已确认", html)
        self.assertIn("已完成 8/8", html)
        self.assertNotIn("都续上了", html)

    def test_half_up_rounding_matches_the_live_refresh(self):
        # 1/16 = 6.25%, rounded to tenths by Math.round in console.js.
        summary = _summary(total_targets=16, today_confirmed_targets=1)
        account = _account_row(
            total_targets=16,
            confirmed_targets=[{"status": "sent"}],
        )

        html = self._render(summary, [account])

        self.assertIn("width: 6.3%", html)
        self.assertIn('data-score>1 / 16<', html)

    def test_weak_evidence_keeps_unconfirmed_remainder_visible(self):
        summary = _summary(
            total_targets=8,
            today_confirmed_targets=1,
            today_page_echo_targets=7,
        )
        account = _account_row(
            total_targets=8,
            confirmed_targets=[{"status": "sent"}],
            page_echo_count=7,
            page_echo_targets=[{"status": "sent_page_echo"}] * 7,
        )

        html = self._render(summary, [account])

        self.assertIn("width: 12.5%", html)
        self.assertIn("7 个目标待确认", html)
        self.assertIn('data-score>1 / 8<', html)

    def test_bar_width_matches_the_accessible_progress(self):
        bar = re.compile(r'role="progressbar" aria-valuenow="(\d+)" aria-valuemin="0" '
                         r'aria-valuemax="(\d+)"><div style="width: ([\d.]+)%')

        for total in range(1, 21):
            for strong in range(total + 1):
                weak = total - strong
                summary = _summary(
                    total_targets=total,
                    today_confirmed_targets=strong,
                    today_page_echo_targets=weak,
                )
                account = _account_row(
                    total_targets=total,
                    confirmed_targets=[{"status": "sent"}] * strong,
                    page_echo_count=weak,
                )

                html = self._render(summary, [account])
                with self.subTest(total=total, strong=strong):
                    match = bar.search(html)
                    self.assertIsNotNone(match)
                    self.assertEqual((strong, total), (int(match[1]), int(match[2])))
                    self.assertLessEqual(float(match[3]), 100)
                    self.assertAlmostEqual(float(match[3]), 100 * strong / total, delta=0.050001)

    def test_ops_panel_no_longer_renders_the_schedule_diagnostics(self):
        # The whole 调度核对 block was removed: the alignment checker flagged the
        # intentional 18:00 fallback line and the trigger reader always reported
        # zero, so every line in it was noise.
        summary = _summary(total_targets=1, today_confirmed_targets=1)
        account = _account_row(
            total_targets=1,
            confirmed_targets=[{"status": "sent"}],
        )

        html = self._render(
            summary,
            [account],
            template="settings.html",
            schedule_alignment={
                "windowEnabled": True,
                "configLabel": "10:00-18:00",
                "fixedLabel": "",
                "detail": "配置已启用发送窗口，但 spool 中的任务行形态不一致",
                "aligned": False,
                "missingTriggers": True,
                "lines": ["*/20 10-17 * * *", "0 18 * * *"],
            },
            recent_triggers=["[AUTO_TRIGGER] 2026-09-19T18:00:11+08:00 unsent fallback start"],
        )

        for gone in (
            "调度核对",
            "需要核对",
            "形态不一致",
            "没有任何触发记录",
            "最近没有可读的定时触发记录",
            "最近触发记录",
            "alignment-row",
            "*/20 10-17",
            "0 18 * * *",
        ):
            with self.subTest(removed=gone):
                self.assertNotIn(gone, html)

        self.assertNotIn("⚠", html)
        self.assertNotIn("——", html)
        # The controls that stay behind must still be there.
        self.assertIn("补发异常", html)
        self.assertNotIn("全部重发", html)
        self.assertIn("仅发送待发送目标", html)
        self.assertIn('action="/ops/run-unsent"', html)
        self.assertIn("自动发送窗口", html)
        self.assertIn("预览效果", html)
        self.assertIn("更新发送窗口", html)

    def test_window_notice_uses_the_icon_notice(self):
        app_module.templates.env.globals["schedule_window_state"] = lambda: {
            "inside": True,
            "label": "10:00-18:00",
            "endHour": 18,
        }
        summary = _summary(total_targets=1, today_confirmed_targets=1)
        account = _account_row(
            total_targets=1,
            confirmed_targets=[{"status": "sent"}],
        )

        html = self._render(summary, [account], template="settings.html")

        self.assertNotIn("⚠", html)
        self.assertIn("现在是发送窗口", html)
        self.assertIn("窗口配置在此期间不可修改", html)


    def test_static_assets_no_longer_ship_the_warning_glyph(self):
        root = Path(app_module.TEMPLATES_DIR).parents[0]
        for name in (
            "templates/dashboard.html",
            "templates/settings.html",
            "static/app.js",
            "static/app.css",
        ):
            with self.subTest(asset=name):
                text = (root / name).read_text(encoding="utf-8")
                self.assertNotIn("⚠", text)


if __name__ == "__main__":
    unittest.main()
