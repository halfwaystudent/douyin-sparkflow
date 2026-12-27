import asyncio
import errno
import os
import re
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from fastapi.testclient import TestClient

from core import tasks
from webui import app as app_module
from webui import login_lock
from webui import ops


class WebUiSafetyTests(unittest.TestCase):
    def setUp(self):
        try:
            login_lock.LOCK_PATH.unlink()
        except FileNotFoundError:
            pass

    def tearDown(self):
        try:
            login_lock.LOCK_PATH.unlink()
        except FileNotFoundError:
            pass

    def test_windows_invalid_pid_probe_is_treated_as_dead(self):
        error = OSError(errno.EINVAL, "invalid pid")
        error.winerror = 87
        with patch.object(ops.os, "kill", side_effect=error):
            self.assertFalse(ops._pid_is_alive(999999))
        with patch.object(tasks.os, "kill", side_effect=error):
            self.assertFalse(tasks._pid_is_alive(999999))

    def test_windows_bad_format_pid_probe_is_treated_as_dead(self):
        # Windows raises ERROR_BAD_FORMAT (11) instead of ERROR_INVALID_PARAMETER
        # (87) for some out-of-range pids; both mean "no live process".
        error = OSError(errno.EINVAL, "bad format pid")
        error.winerror = 11
        with patch.object(ops.os, "kill", side_effect=error):
            self.assertFalse(ops._pid_is_alive(99999999))
        with patch.object(tasks.os, "kill", side_effect=error):
            self.assertFalse(tasks._pid_is_alive(99999999))

    def test_schedule_alignment_flags_window_lines_without_configured_window(self):
        window_line = (
            "*/20 10-17 * * * env SPARKFLOW_TRIGGER_LABEL='scheduled send' "
            "bash /app/scripts/run_scheduled_task.sh"
        )
        with (
            patch.object(
                ops,
                "get_config",
                return_value={"dailySendWindow": {"enabled": False}},
            ),
            patch.object(ops, "read_crontab", return_value=window_line + "\n"),
            patch.object(ops, "current_daily_schedule", return_value="18:20"),
        ):
            alignment = ops.get_schedule_alignment()

        self.assertFalse(alignment["aligned"])
        self.assertEqual(["window"], alignment["kinds"])
        self.assertIn("窗口式任务行", alignment["detail"])

    def test_schedule_alignment_accepts_a_fixed_single_run(self):
        fixed_line = (
            "20 18 * * * env SPARKFLOW_TRIGGER_LABEL='scheduled send' "
            "bash /app/scripts/run_scheduled_task.sh\n"
            ""
        )
        with (
            patch.object(
                ops,
                "get_config",
                return_value={"dailySendWindow": {"enabled": False}},
            ),
            patch.object(ops, "read_crontab", return_value=fixed_line + "\n"),
            patch.object(ops, "current_daily_schedule", return_value="18:20"),
        ):
            alignment = ops.get_schedule_alignment()

        self.assertTrue(alignment["aligned"])
        self.assertEqual(["fixed"], alignment["kinds"])

    def test_window_interval_is_pinned_to_twenty_minutes(self):
        # The console no longer offers an interval input, so a stale or hand
        # written value must not be able to change the real cadence.
        for typed in ("10:00-18:00/5m", "10:00-18:00/20m", "10:00-18:00/45m"):
            parsed = ops.parse_schedule_string(typed)
            self.assertEqual(20, parsed["scheduleIntervalMinutes"])
            self.assertEqual("10:00-18:00/20m", ops._format_window_schedule(parsed))

    def test_window_state_reports_whether_now_is_inside(self):
        import datetime as datetime_module

        with patch.object(ops, "current_daily_schedule", return_value="10:00-18:00/20m"):
            self.assertTrue(
                ops.schedule_window_state(
                    now=datetime_module.datetime(2026, 9, 18, 11, 0)
                )["inside"]
            )
            self.assertFalse(
                ops.schedule_window_state(
                    now=datetime_module.datetime(2026, 9, 18, 20, 0)
                )["inside"]
            )
            # The end hour is exclusive: 18:00 is already outside the window.
            self.assertFalse(
                ops.schedule_window_state(
                    now=datetime_module.datetime(2026, 9, 18, 18, 0)
                )["inside"]
            )
        with patch.object(ops, "current_daily_schedule", return_value="18:20"):
            self.assertFalse(ops.schedule_window_state()["enabled"])

    def test_preview_daily_schedule_validates_and_estimates(self):
        with (
            patch.object(
                ops,
                "get_config",
                return_value={
                    "sendStrategy": {
                        "messageIntervalSecondsMin": 10,
                        "messageIntervalSecondsMax": 10,
                    }
                },
            ),
            patch.object(
                ops,
                "get_send_console_snapshot",
                return_value={"summary": {"total_targets": 17, "enabled_accounts": 1}},
            ),
        ):
            preview = ops.preview_daily_schedule("10:00-18:00/20m")

        self.assertTrue(preview["ok"])
        self.assertEqual("10:00-18:00/20m", preview["label"])
        self.assertTrue(preview["nextTriggerAt"])
        self.assertEqual(17, preview["targetCount"])
        self.assertGreater(preview["estimatedRunSeconds"], 0)
        self.assertEqual(24, preview["slotsPerDay"])

        bad = ops.preview_daily_schedule("10:00-18:00/0m")
        self.assertFalse(bad["ok"])
        self.assertTrue(bad["error"])

    def test_fixed_time_preview_explains_the_mode(self):
        with (
            patch.object(ops, "get_config", return_value={}),
            patch.object(
                ops,
                "get_send_console_snapshot",
                return_value={"summary": {"total_targets": 0, "enabled_accounts": 0}},
            ),
        ):
            preview = ops.preview_daily_schedule("18:20")

        self.assertTrue(preview["ok"])
        self.assertEqual("18:20", preview["label"])
        self.assertEqual(1, preview["slotsPerDay"])
        self.assertTrue(any("单次固定时间" in text for text in preview["warnings"]))

    def test_log_summary_counts_levels_and_categories(self):
        # read_log_tail returns the tail as one newline-joined string, which is
        # what the summary has to split; stubbing it with a list used to hide the
        # fact that the caller iterated characters instead of lines.
        tail = "\n".join(
            [
                "2026-09-18 10:00:00 - app - ERROR - tasks.py:1 - friend_index_stale blocked the run",
                "2026-09-18 10:00:01 - app - WARNING - tasks.py:2 - protocol_sender_failed",
                "2026-09-18 10:00:02 - app - INFO - tasks.py:3 - nothing notable",
                "plain line without a level",
            ]
        )
        with patch.object(ops, "read_log_tail", return_value=tail):
            summary = ops.summarize_log_tail()

        self.assertEqual(4, summary["lines"])
        self.assertEqual(1, summary["levels"]["ERROR"])
        self.assertEqual(1, summary["levels"]["WARNING"])
        self.assertEqual(1, summary["levels"]["INFO"])
        counts = {item["category"]: item["count"] for item in summary["categories"]}
        self.assertEqual(1, counts["friend_index_stale"])
        self.assertEqual(1, counts["protocol_sender_failed"])

    def test_missing_optional_runtime_tools_do_not_log_warnings(self):
        with (
            patch.object(ops.subprocess, "run", side_effect=FileNotFoundError("missing")),
            patch.object(ops, "running_in_container", return_value=False),
            patch.object(ops.logger, "warning") as warning,
            patch.object(ops.logger, "debug") as debug,
        ):
            result = ops.run_command(["docker", "ps"])
            self.assertEqual(1, result.returncode)
            ops.read_crontab()

        warning.assert_not_called()
        self.assertGreaterEqual(debug.call_count, 2)

    def test_stale_lock_inspection_does_not_delete_file(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            lock_path = root / "logs" / "task.run.lock"
            lock_path.parent.mkdir(parents=True)
            lock_path.write_text("99999999\n", encoding="utf-8")
            old = time.time() - 10800
            os.utime(lock_path, (old, old))

            with patch.object(ops, "repo_root", return_value=root):
                status = ops.task_run_lock_status()

            self.assertTrue(lock_path.exists())
            self.assertTrue(status["stale"])
            self.assertFalse(status["running"])
            self.assertEqual("owner_pid_missing", status["staleReason"])

    def test_overview_snapshot_excludes_sensitive_payloads(self):
        send_console = {
            "now": "2026-07-10T22:00:00+08:00",
            "summary": {
                "enabled_accounts": 1,
                "total_targets": 2,
                "today_confirmed_targets": 1,
                "today_unconfirmed_targets": 1,
                "today_page_echo_targets": 1,
                "today_failed_targets": 0,
                "today_account_blocked_targets": 0,
                "today_attention_targets": 1,
                "today_pending_targets": 0,
                "today_unprocessed_targets": 0,
                "today_remaining_targets": 1,
                "today_warning_count": 0,
                "last_confirmed_at": "2026-07-10T21:00:00+08:00",
                "all_confirmed": False,
            },
            "accounts": [
                {
                    "unique_id": "account-1",
                    "username": "Account",
                    "state": "attention",
                    "total_targets": 2,
                    "confirmed_targets": [{"message": "secret message"}],
                    "page_echo_targets": [{"message": "secret page echo"}],
                    "page_echo_count": 1,
                    "attention_count": 1,
                    "pending_count": 0,
                    "last_confirmed_at": "2026-07-10T21:00:00+08:00",
                }
            ],
        }

        with (
            patch.object(ops, "get_send_console_snapshot", return_value=send_console),
            patch.object(
                ops,
                "get_schedule_snapshot",
                return_value={"label": "10:00-18:00/20m", "nextTriggerAt": ""},
            ),
            patch.object(
                ops,
                "task_run_lock_status",
                return_value={"running": False, "stale": False, "ageSeconds": 0},
            ),
        ):
            payload = ops.get_overview_snapshot()

        serialized = repr(payload)
        self.assertNotIn("secret message", serialized)
        self.assertNotIn("cookies", serialized)
        self.assertNotIn("serverReceipt", serialized)
        self.assertNotIn("reason", serialized)
        self.assertEqual(1, payload["summary"]["attention"])

    def test_primary_pages_and_local_icons_render(self):
        client = TestClient(app_module.app, raise_server_exceptions=False)
        self.assertEqual(200, client.get("/login").status_code)
        self.assertEqual(200, client.get("/static/lucide.min.js").status_code)

        with patch.object(app_module, "current_user", return_value="admin"):
            for path in ("/", "/ops/send-console", "/ops/logs"):
                response = client.get(path)
                self.assertEqual(200, response.status_code, path)
                self.assertEqual("no-store", response.headers["cache-control"])

    def test_login_desktop_timeout_is_wrapped_as_runtime_error(self):
        with patch.object(app_module.urllib.request, "urlopen", side_effect=TimeoutError("timed out")):
            with self.assertRaisesRegex(RuntimeError, "login-desktop unavailable: timed out"):
                app_module.call_login_desktop("/open-login", method="POST", payload={})

    def test_login_desktop_open_uses_extended_startup_timeout(self):
        client = TestClient(app_module.app)
        with (
            patch.object(app_module, "current_user", return_value="admin"),
            patch.object(
                app_module,
                "current_principal",
                return_value={"username": "admin", "role": "admin", "account_refs": [], "session_id": "session-1"},
            ),
            patch.object(app_module, "validate_csrf", return_value=True),
            patch.object(app_module, "call_login_desktop", return_value={}) as call_login,
        ):
            response = client.post("/login-desktop/open", data={"csrf_token": "test"})

        self.assertEqual(200, response.status_code)
        call_login.assert_called_once_with("/open-login", method="POST", payload={"interaction_key": response.json()["workspace"]["ticket"]}, timeout=90)

    def test_websocket_relay_cleans_up_pending_tasks(self):
        cleaned_up = []

        async def completes():
            return None

        async def waits_forever():
            try:
                await asyncio.Event().wait()
            finally:
                cleaned_up.append(True)

        asyncio.run(app_module._run_websocket_relays(completes(), waits_forever()))
        self.assertEqual([True], cleaned_up)

    def test_login_desktop_urls_honor_container_environment(self):
        with (
            patch.dict(
                os.environ,
                {
                    "SPARKFLOW_LOGIN_DESKTOP_API_URL": "http://login-desktop:18090",
                    "SPARKFLOW_LOGIN_DESKTOP_PUBLIC_URL": "http://127.0.0.1:8788/vnc.html",
                },
            ),
            patch.object(app_module, "get_app_settings", return_value={}),
        ):
            self.assertEqual("http://login-desktop:18090", app_module.login_desktop_api_url())
            request = type("Request", (), {"url": type("Url", (), {"hostname": "example", "scheme": "http"})()})()
            self.assertEqual(
                "http://127.0.0.1:8788/vnc.html",
                app_module.login_desktop_public_url(request),
            )

    def test_login_desktop_defaults_to_authenticated_same_origin_proxy(self):
        request = type("Request", (), {"url": type("Url", (), {"hostname": "example", "scheme": "https"})()})()
        with (
            patch.dict(
                os.environ,
                {
                    "SPARKFLOW_LOGIN_DESKTOP_PUBLIC_URL": "",
                    "SPARKFLOW_LOGIN_DESKTOP_MODE": "novnc",
                },
                clear=False,
            ),
            patch.object(app_module, "get_app_settings", return_value={}),
        ):
            url = app_module.login_desktop_public_url(request)

        self.assertTrue(url.startswith("/login-desktop/proxy/vnc.html?"))
        self.assertIn("path=/login-desktop/proxy/websockify", url)

    def test_login_desktop_defaults_to_native_mode_on_windows(self):
        request = type("Request", (), {"url": type("Url", (), {"hostname": "example", "scheme": "http"})()})()
        with (
            patch.dict(os.environ, {"SPARKFLOW_LOGIN_DESKTOP_PUBLIC_URL": "", "SPARKFLOW_LOGIN_DESKTOP_MODE": "native"}, clear=False),
            patch.object(app_module, "get_app_settings", return_value={}),
        ):
            url = app_module.login_desktop_public_url(request)
        if os.name == "nt":
            self.assertEqual("", url)
        else:
            self.assertTrue(url.startswith("/login-desktop/proxy/vnc.html?"))

    def test_login_desktop_http_proxy_requires_auth_and_forwards_assets(self):
        client = TestClient(app_module.app)
        unauthenticated = client.get(
            "/login-desktop/proxy/vnc.html",
            follow_redirects=False,
        )
        self.assertEqual(303, unauthenticated.status_code)
        self.assertEqual("/login", unauthenticated.headers["location"])

        with (
            patch.object(app_module, "current_user", return_value="admin"),
            patch.object(
                app_module,
                "current_principal",
                return_value={"username": "admin", "role": "admin", "account_refs": [], "session_id": "session-1"},
            ),
            patch.object(app_module, "get_login_lock", return_value={"username": "admin", "session_id": ""}),
            patch.object(app_module, "owns_login_lock", return_value=True),
            patch.object(
                app_module,
                "fetch_login_desktop_asset",
                return_value=(200, {"Content-Type": "text/html"}, b"<html>noVNC</html>"),
            ) as fetch_asset,
        ):
            response = client.get("/login-desktop/proxy/vnc.html?autoconnect=1")

        self.assertEqual(200, response.status_code)
        self.assertTrue(response.headers["content-type"].startswith("text/html"))
        self.assertIn("noVNC", response.text)
        fetch_asset.assert_called_once_with("vnc.html", "autoconnect=1")

    def test_login_qr_proxy_requires_auth_and_returns_png(self):
        client = TestClient(app_module.app)
        unauthenticated = client.get("/login-desktop/qr", follow_redirects=False)
        self.assertEqual(303, unauthenticated.status_code)

        upstream = Mock()
        upstream.read.return_value = b"fake-png"
        with (
            patch.object(app_module, "current_user", return_value="admin"),
            patch.object(
                app_module,
                "current_principal",
                return_value={"username": "admin", "role": "admin", "account_refs": [], "session_id": "session-1"},
            ),
            patch.object(app_module, "get_login_lock", return_value={"username": "admin", "session_id": ""}),
            patch.object(app_module, "owns_login_lock", return_value=True),
            patch.object(app_module.urllib.request, "urlopen", return_value=upstream),
        ):
            response = client.get("/login-desktop/qr")

        self.assertEqual(200, response.status_code)
        self.assertEqual("image/png", response.headers["content-type"])
        self.assertEqual("no-store, max-age=0", response.headers["cache-control"])
        self.assertEqual(b"fake-png", response.content)

    def test_login_qr_upstream_failures_are_classified(self):
        # The frontend can only show "Douyin unreachable" vs "service down" if
        # the 502 carries a machine-readable reason instead of plain text.
        client = TestClient(app_module.app)
        http_error = app_module.urllib.error.HTTPError(
            "http://login-desktop/qr", 500, "boom", {}, None
        )
        cases = (
            (http_error, 502, "douyin_unreachable"),
            (app_module.urllib.error.URLError("refused"), 502, "service_unavailable"),
            # A slow page holding the lock is "busy" and must stay retryable.
            (TimeoutError("timed out"), 503, "page_busy"),
            (app_module.urllib.error.URLError(TimeoutError("timed out")), 503, "page_busy"),
        )
        for error, status, category in cases:
            with self.subTest(category=category), (
                patch.object(app_module, "current_user", return_value="admin")
            ), patch.object(
                app_module,
                "current_principal",
                return_value={"username": "admin", "role": "admin", "account_refs": [], "session_id": "session-1"},
            ), patch.object(
                app_module, "get_login_lock", return_value={"username": "admin", "session_id": ""}
            ), patch.object(app_module, "owns_login_lock", return_value=True), patch.object(
                app_module.urllib.request, "urlopen", side_effect=error
            ):
                response = client.get("/login-desktop/qr")
            self.assertEqual(status, response.status_code)
            payload = response.json()
            self.assertEqual(category, payload["category"])
            self.assertTrue(payload["message"])

    def test_login_workspace_contains_mobile_qr_controls(self):
        page = (Path(app_module.TEMPLATES_DIR) / "login_workspace.html").read_text(encoding="utf-8")
        controller = (Path(app_module.STATIC_DIR) / "login-workspace.js").read_text(encoding="utf-8")
        self.assertIn("data-qr-img", page)
        self.assertIn("data-v4-refresh", page)
        v4 = (Path(app_module.STATIC_DIR) / "login-workspace-v4.js").read_text(encoding="utf-8")
        self.assertIn("fetch('/login-desktop/qr'", v4)
        self.assertIn("fetch('/login-desktop/qr/refresh'", v4)

    def test_login_workspace_loads_inside_dashboard_frame(self):
        script = (Path(app_module.STATIC_DIR) / "app.js").read_text(encoding="utf-8")
        self.assertIn('postForm("/login-desktop/open"', script)
        self.assertIn("renderWorkspace(data.workspace", script)
        self.assertNotIn('window.open("about:blank"', script)
        self.assertNotIn("popup.location", script)

    # Save progress, confirmation, duplicate clicks and interrupted-result
    # recovery are exercised through Chromium in test_async_save_browser.py.

    def test_save_and_close_do_not_wait_for_the_next_workspace(self):
        source = Path(app_module.__file__).read_text(encoding="utf-8")
        save = source[source.index('@app.post("/login-desktop/save")'):]
        self.assertIn('await asyncio.to_thread(call_login_desktop, "/export"', save)
        self.assertIn("_reset_and_promote_later()", save)
        self.assertNotIn("await _reset_and_promote()", save)
        close = source[source.index('@app.post("/login-desktop/close")'):source.index('@app.post("/login-desktop/release")')]
        self.assertIn("_reset_and_promote_later()", close)
        later = source[source.index("def _reset_and_promote_later"):]
        later = later[: later.index("release_tasks.discard") + len("release_tasks.discard")]
        # Keep a reference, or the event loop may drop the running task.
        self.assertIn("release_tasks.add(task)", later)

    def test_add_account_shows_progress_from_the_click(self):
        # Opening a cold login browser takes tens of seconds; the click must
        # answer at once and the button must not invite a second open.
        script = (Path(app_module.STATIC_DIR) / "app.js").read_text(encoding="utf-8")
        # The click handler, not startOpening(), which also walks these buttons.
        self.assertIn('postForm("/login-desktop/open"', script)
        self.assertIn("acquiringWorkspace", script)
        self.assertIn('workspace.state === "queued"', script)

    def test_a_fresh_grant_loads_the_remote_browser_once(self):
        # renderWorkspace already loads the frame for a new ticket; loading it
        # again in the click handler reconnected noVNC mid-handshake.
        script = (Path(app_module.STATIC_DIR) / "app.js").read_text(encoding="utf-8")
        # The click handler, not startOpening(), which also walks these buttons.
        self.assertIn("renderWorkspace(data.workspace", script)
        self.assertIn("workspaceVersion", script)
        self.assertNotIn("loadFrame(true)", script)

    def test_qr_proxy_waits_upstream_and_open_does_not_block(self):
        source = Path(app_module.__file__).read_text(encoding="utf-8")
        self.assertIn('/qr?wait={LOGIN_QR_WAIT_SECONDS}', source)
        # Upstream may add ~3s to the wait; it must stay inside the 20s proxy timeout.
        self.assertLessEqual(app_module.LOGIN_QR_WAIT_SECONDS + 3, 20)
        self.assertIn('await asyncio.to_thread(call_login_desktop, "/open-login"', source)
        self.assertNotIn('            call_login_desktop("/open-login"', source)

    def test_runtime_pill_follows_the_workspace_state(self):
        # A held workspace is warning-toned close to its lease renewal; the
        # label must still say it is in use, not that the operator is queued.
        script = (Path(app_module.STATIC_DIR) / "app.js").read_text(encoding="utf-8")
        start = script.index("const setStatus = ")
        block = script[start:script.index("const postForm = ", start)]
        self.assertNotIn('tone === "warning" ? "排队中"', block)
        self.assertIn('state === "active"', block)
        self.assertIn('state === "queued"', block)

    def test_qr_upstream_failure_leaves_the_refresh_button_usable(self):
        # A 502 ends the QR poll; the button the grant set to "读取中…" must be
        # re-enabled, or the copy's "点击刷新二维码" cannot be acted on.
        script = (Path(app_module.STATIC_DIR) / "login-workspace-v4.js").read_text(encoding="utf-8")
        self.assertIn("刷新请求未完成，请再试一次", script)
        self.assertIn("refreshBtn.disabled", script)

    def test_login_workspace_recovers_when_the_lease_is_gone(self):
        script = (Path(app_module.STATIC_DIR) / "app.js").read_text(encoding="utf-8")
        page = (Path(app_module.TEMPLATES_DIR) / "login_workspace.html").read_text(encoding="utf-8")
        self.assertIn("data-recover-login-workspace", page)
        self.assertIn("recoverLease", script)
        self.assertIn('state: "closed"', script)

    def test_schedule_sync_writes_configured_window_to_shared_spool(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            cron_path = Path(temp_dir) / "root"
            with (
                patch.object(ops, "HOST_CRONTAB_PATH", cron_path),
                patch.object(ops, "running_in_container", return_value=True),
                patch.object(ops, "read_crontab", return_value=""),
                patch.object(
                    ops,
                    "get_config",
                    return_value={
                        "dailySendWindow": {
                            "enabled": True,
                            "startHour": 10,
                            "endHour": 18,
                            "scheduleIntervalMinutes": 20,
                        }
                    },
                ),
            ):
                result = ops.sync_daily_schedule_from_config()

            self.assertEqual(0, result.returncode)
            text = cron_path.read_text(encoding="utf-8")
            self.assertIn("*/20 10-17 * * *", text)
            self.assertIn("0 18 * * *", text)
            self.assertIn("run_scheduled_task.sh", text)
            self.assertNotIn("docker exec", text)

    def test_overview_api_requires_authentication_and_disables_cache(self):
        client = TestClient(app_module.app)
        response = client.get("/api/ops/overview")

        self.assertEqual(401, response.status_code)
        self.assertEqual("no-store", response.headers["cache-control"])

        with (
            patch.object(app_module, "current_user", return_value="admin"),
            patch.object(
                app_module,
                "current_principal",
                return_value={"username": "admin", "role": "admin", "account_refs": [], "session_id": "session-1"},
            ),
            patch.object(
                app_module,
                "get_overview_snapshot",
                return_value={
                    "now": "2026-07-10T22:00:00+08:00",
                    "schedule": {},
                    "task": {},
                    "summary": {},
                    "accounts": [],
                },
            ),
        ):
            response = client.get("/api/ops/overview")

        self.assertEqual(200, response.status_code)
        self.assertEqual("no-store", response.headers["cache-control"])

    def test_public_settings_and_template_do_not_expose_server_password(self):
        with patch.object(
            app_module,
            "get_app_settings",
            return_value={
                "server_host": "example",
                "server_username": "root",
                "server_password": "secret",
                "session_secret": "secret",
                "admin_password_hash": "hash",
                "compose_root": "/opt/app",
                "ui_port": 8787,
                "login_desktop_api_url": "http://127.0.0.1:18090",
            },
        ):
            public = app_module.public_app_settings()

        self.assertNotIn("server_password", public)
        self.assertNotIn("session_secret", public)
        for template in Path(app_module.TEMPLATES_DIR).glob("*.html"):
            text = template.read_text(encoding="utf-8")
            with self.subTest(template=template.name):
                self.assertNotIn("server_password", text)
                self.assertNotIn("server_username", text)
                self.assertNotIn("server_host", text)


if __name__ == "__main__":
    unittest.main()
