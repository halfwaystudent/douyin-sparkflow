from datetime import datetime
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from webui import app as app_module


ADMIN = {"username": "admin", "role": "admin", "account_refs": [], "session_id": "s-admin"}
FRIEND = {"username": "zxb", "role": "user", "account_refs": ["ref-1"], "session_id": "s-user"}

ACCOUNTS = [
    {
        "unique_id": "1001",
        "account_ref": "ref-1",
        "username": "主号",
        "enabled": True,
        "login_generation": "generation-ref-1",
        "targets": ["阿杰"],
        "friends_cache": ["阿杰", "晓晓"],
    },
    {
        "unique_id": "1002",
        "account_ref": "ref-2",
        "username": "小号",
        "enabled": False,
        "login_generation": "generation-ref-2",
        "targets": [],
        "friends_cache": [],
    },
]


def _snapshot():
    summary = {
        "total_targets": 4,
        "enabled_accounts": 1,
        "today_confirmed_targets": 1,
        "today_page_echo_targets": 1,
        "today_receipt_only_targets": 0,
        "today_unconfirmed_targets": 1,
        "today_failed_targets": 0,
        "today_account_blocked_targets": 0,
        "today_attention_targets": 1,
        "today_pending_targets": 1,
        "today_unprocessed_targets": 0,
        "last_confirmed_display": "10-03 14:02",
    }
    row = {
        "unique_id": "1001",
        "username": "主号",
        "state": "attention",
        "total_targets": 4,
        "confirmed_targets": [{"target": "阿杰", "confirmationLabel": "服务端回执", "message": "hi"}],
        "page_echo_targets": [],
        "page_echo_count": 1,
        "receipt_only_targets": [],
        "receipt_only_count": 0,
        "unconfirmed_targets": [{"target": "晓晓", "categoryLabel": "待核验", "attemptCount": 1}],
        "failed_targets": [],
        "pending_targets": [],
        "unprocessed_targets": [],
        "account_blocked_targets": [],
        "attention_count": 1,
        "pending_count": 1,
        "warnings": [],
        "account_failure": {},
        "friend_index_meta": {},
        "friend_index_count": 0,
    }
    return {
        "send_console": {"summary": summary, "accounts": [row], "nowDisplay": "10-03 14:20"},
        "task_lock": {"running": False, "stale": False, "ageSeconds": 0},
        "schedule": {"label": "10:00-18:00/20m", "nextTriggerDisplay": "10-03 14:40"},
        "daily_schedule": "10:00-18:00/20m",
        "containers": [],
    }


def _visible(principal, accounts=None):
    del accounts
    if principal and principal.get("role") == "admin":
        return [dict(item) for item in ACCOUNTS]
    refs = set((principal or {}).get("account_refs", []))
    return [dict(item) for item in ACCOUNTS if item["account_ref"] in refs]


class RedesignedPagesTests(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(app_module.app, raise_server_exceptions=True)
        patches = [
            # Never touch the real account store from these rendering tests.
            patch.object(app_module, "get_userData", return_value=[dict(item) for item in ACCOUNTS]),
            patch.object(app_module, "get_visible_accounts", side_effect=_visible),
            patch("core.flame_sync.maybe_auto_sync", return_value={}),
            patch("webui.ops.get_send_console_snapshot", side_effect=lambda *a, **kw: _snapshot()["send_console"]),
            patch.object(app_module, "get_ops_snapshot", side_effect=lambda **_: _snapshot()),
            patch.object(app_module, "get_config", return_value={
                "messageTemplate": "续火花",
                "sendStrategy": {"messageVariants": [], "shuffleTargets": True,
                                 "messageIntervalSecondsMin": 45, "messageIntervalSecondsMax": 150},
            }),
            patch.object(app_module, "get_web_users", return_value=[]),
            patch("core.personal_streak.preferences", return_value={
                "enabled": False, "time": "18:00", "end_time": "20:00",
                "timezone": "Asia/Shanghai", "messages": [], "next_run_at": "",
            }),
        ]
        for item in patches:
            item.start()
            self.addCleanup(item.stop)

    def _as(self, principal):
        user = patch.object(app_module, "current_user", return_value=principal["username"])
        who = patch.object(app_module, "current_principal", return_value=principal)
        user.start()
        who.start()
        self.addCleanup(user.stop)
        self.addCleanup(who.stop)

    def _get(self, path):
        return self.client.get(path, follow_redirects=False)

    def test_every_page_renders_for_an_admin(self):
        self._as(ADMIN)
        for path, marker in (
            ("/", "有 1 个目标需要处理"),
            ("/ops/send-console", "账号明细"),
            ("/accounts", "friend-picker"),
            ("/login-workspace", 'id="login-desktop-controls"'),
            ("/settings", 'id="users"'),
            ("/ops/logs", 'data-page="logs"'),
        ):
            with self.subTest(path=path):
                response = self._get(path)
                self.assertEqual(200, response.status_code)
                self.assertEqual("no-store", response.headers["cache-control"])
                self.assertIn(marker, response.text)
                self.assertIn('href="/ops/logs"', response.text)

    def test_a_normal_user_sees_only_their_own_pages(self):
        self._as(FRIEND)
        for path in ("/", "/ops/send-console", "/accounts", "/login-workspace", "/settings"):
            with self.subTest(path=path):
                response = self._get(path)
                self.assertEqual(200, response.status_code)
                self.assertNotIn('href="/ops/logs"', response.text)
        self.assertEqual(403, self._get("/ops/logs").status_code)

        settings_page = self._get("/settings").text
        self.assertIn('action="/account/password"', settings_page)
        for admin_only in ('action="/config"', 'action="/ops/schedule"', 'action="/settings"', "/admin/users/create"):
            self.assertNotIn(admin_only, settings_page)

        accounts_page = self._get("/accounts").text
        self.assertIn("主号", accounts_page)
        self.assertNotIn("小号", accounts_page)
        # Owners may delete their own account; another user's account is not
        # rendered at all, so its delete form cannot appear either.
        self.assertIn("/accounts/1001/delete", accounts_page)
        self.assertNotIn("/accounts/1002/delete", accounts_page)

    def test_anonymous_visitors_are_sent_to_login(self):
        for path in ("/", "/accounts", "/login-workspace", "/settings"):
            with self.subTest(path=path):
                response = self._get(path)
                self.assertEqual(303, response.status_code)
                self.assertEqual("/login", response.headers["location"])

    def test_relogin_preselects_only_a_visible_account(self):
        self._as(FRIEND)
        page = self._get("/login-workspace?relogin_ref=ref-1&generation=generation-ref-1").text
        self.assertIn('data-inline-start data-relogin-unique-id="1001"', page)
        self.assertIn('data-browser-open', page)
        self.assertIn('class="button button-soft login-desktop-save" type="button" data-relogin-unique-id="1001"', page)
        self.assertIn('data-relogin-account-ref="ref-1"', page)
        self.assertIn('data-login-generation="generation-ref-1"', page)

        hidden = self._get("/login-workspace?relogin_ref=ref-2&generation=generation-ref-2")
        self.assertEqual(404, hidden.status_code)
        self.assertEqual("Account not found", hidden.text)

    def test_accounts_page_links_relogin_to_the_login_page(self):
        self._as(ADMIN)
        page = self._get("/accounts").text
        self.assertIn('href="/login-workspace?relogin_ref=ref-1&amp;generation=generation-ref-1#start"', page)
        # Only the login page hosts the workspace controls.
        self.assertNotIn("login-desktop-controls", page)
        self.assertNotIn("login-desktop-controls", self._get("/").text)

    def test_accounts_page_shows_patrol_conclusion_and_every_group_row(self):
        self._as(ADMIN)
        original = ACCOUNTS[0].get("patrol")
        ACCOUNTS[0]["patrol"] = {
            "checkedAt": "2026-10-24T09:30:00+00:00",
            "trigger": "scheduled",
            "completed": True,
            "conclusion": "ok",
            "login": {"ok": True},
            "targets": [
                {"target": "群聊：已找到", "status": "found"},
                {"target": "群聊：改名", "status": "renamed", "oldName": "群聊：改名", "newName": "新群名"},
                {"target": "群聊：缺失", "status": "missing"},
                {"target": "群聊：未核对", "status": "unchecked"},
                {"target": "群聊：重名", "status": "unbound", "kind": "group"},
            ],
        }
        self.addCleanup(lambda: ACCOUNTS[0].__setitem__("patrol", original))

        page = self._get("/accounts").text

        self.assertIn('data-patrol-conclusion="ok">正常</span>', page)
        for label in ("群聊：已找到", "新群名", "群聊：缺失", "群聊：未核对", "群聊：重名"):
            with self.subTest(label=label):
                self.assertIn(label, page)

    def test_accounts_page_lists_disabled_accounts_after_enabled_ones(self):
        self._as(ADMIN)
        page = self._get("/accounts").text
        enabled = page.index('data-acct-select="ref-1"')
        disabled = page.index('data-acct-select="ref-2"')
        self.assertLess(enabled, disabled)
        self.assertNotIn("已停用", page[enabled:page.index("</button>", enabled)])
        self.assertIn("已停用", page[disabled:page.index("</button>", disabled)])
        self.assertLess(page.index('data-acct-panel="ref-1"'), page.index('data-acct-panel="ref-2"'))

    def test_send_console_filters_by_status_account_and_target_name(self):
        self._as(ADMIN)
        original_row = _snapshot()["send_console"]["accounts"][0]
        filtered_row = dict(original_row)
        filtered_row.update({
            "confirmed_targets": [{"target": "已确认好友", "confirmationLabel": "服务端回执", "message": "hi"}],
            "unconfirmed_targets": [{"target": "待核验好友", "categoryLabel": "待核验", "attemptCount": 1}],
            "failed_targets": [{"target": "失败好友", "categoryLabel": "发送失败", "attemptCount": 1}],
            "pending_targets": [{"target": "等待好友", "status": "pending", "friendIndex": {}}],
            "unprocessed_targets": [],
        })
        snapshot = _snapshot()
        snapshot["send_console"]["accounts"] = [filtered_row]
        with patch.object(app_module, "get_ops_snapshot", return_value=snapshot):
            confirmed = self._get("/ops/send-console?status=confirmed&account=1001&q=%E5%B7%B2%E7%A1%AE%E8%AE%A4").text
            attention = self._get("/ops/send-console?status=attention").text
            pending = self._get("/ops/send-console?status=pending").text

        self.assertIn("已确认好友", confirmed)
        self.assertNotIn("待核验好友", confirmed)
        self.assertNotIn("待核验好友", attention)
        self.assertIn("失败好友", attention)
        self.assertNotIn("已确认好友", attention)
        self.assertIn("待核验好友", pending)
        self.assertNotIn("失败好友", pending)

    def test_send_console_ignores_invalid_filters_and_escapes_query(self):
        self._as(ADMIN)
        response = self._get('/ops/send-console?status=bad&account=missing&q=%3Cscript%3Ealert(1)%3C%2Fscript%3E')

        self.assertEqual(200, response.status_code)
        self.assertNotIn("<script>alert(1)</script>", response.text)
        self.assertNotIn("阿杰", response.text)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", response.text)

    def test_accounts_page_separates_manual_group_targets_from_friends(self):
        self._as(ADMIN)
        original = list(ACCOUNTS[0]["targets"])
        original_bindings = ACCOUNTS[0].get("group_target_bindings")
        original_cache = ACCOUNTS[0].get("group_cache")
        ACCOUNTS[0]["targets"] = ["阿杰", "群聊：同名会话", "群聊：已绑定群"]
        ACCOUNTS[0]["group_target_bindings"] = {"群聊：已绑定群": "1234"}
        ACCOUNTS[0]["group_cache"] = [{"name": '<img src=x onerror=alert(1)>', "conversationId": "1234"}]
        self.addCleanup(lambda: ACCOUNTS[0].__setitem__("targets", original))
        self.addCleanup(lambda: ACCOUNTS[0].__setitem__("group_target_bindings", original_bindings))
        self.addCleanup(lambda: ACCOUNTS[0].__setitem__("group_cache", original_cache))

        page = self._get("/accounts").text
        script = (Path(app_module.STATIC_DIR) / "app.js").read_text(encoding="utf-8")

        self.assertIn("选择目标好友", page)
        self.assertIn("群聊目标", page)
        self.assertNotIn("群聊目标（手动添加）", page)
        self.assertNotIn("已绑定群\n", page)
        self.assertNotIn('\\u003cimg src=x onerror=alert(1)\\u003e', page)
        self.assertNotIn('<img src=x onerror=alert(1)>', page)
        self.assertIn('id="groups-cache-ref-1">[]</script>', page)
        self.assertIn('/accounts/1001/picker-cache?ref=ref-1&amp;generation=generation-ref-1', page)
        self.assertIn('name="group_targets"', page)
        self.assertIn('data-group-targets="true"', page)
        self.assertIn("同名会话", page)
        self.assertIn("群名重复时会拒绝发送", page)
        self.assertIn("好友与群聊分别保存", page)
        self.assertIn("群火花状态请以发送明细为准", page)
        self.assertIn("const isGroupTarget", script)
        # Typing in the group box must not be rewritten mid-input (it used to
        # drop newlines); the server normalizes group targets on save.
        self.assertNotIn("groupTextarea.value =", script)

    def test_old_single_page_anchors_redirect_to_the_new_pages(self):
        base = (Path(app_module.TEMPLATES_DIR) / "base.html").read_text(encoding="utf-8")
        for anchor, target in (
            ("#account-management", "/accounts"),
            ("#interactive-login-section", "/login-workspace"),
            ("#config-panel", "/settings#messages"),
            ("#ops-panel", "/settings#ops"),
            ("#settings-panel", "/settings#system"),
            ("#user-management", "/settings#users"),
            ("#password-panel", "/settings#password"),
        ):
            with self.subTest(anchor=anchor):
                self.assertIn(f'"{anchor}": "{target}"', base)

    def test_legacy_encoded_fragment_paths_redirect_to_safe_query_anchors(self):
        self._as(ADMIN)
        for path, location in (
            ("/settings%23notify", "/settings?_anchor=notify"),
            ("/accounts%23account-1001", "/accounts?_anchor=account-1001"),
            ("/ops/send-console%23account-1001", "/ops/send-console?_anchor=account-1001"),
        ):
            response = self._get(path + "?next=https%3A%2F%2Fevil.test")
            self.assertEqual(303, response.status_code)
            self.assertEqual(location, response.headers["location"])
        self.assertEqual(404, self._get("/accounts%23account-invalid").status_code)
        self.assertEqual(404, self._get("/ops/send-console%23account-invalid").status_code)

    def test_favicon_is_served(self):
        response = self._get("/favicon.ico")
        self.assertEqual(200, response.status_code)
        self.assertIn("svg", response.headers["content-type"])

    def test_form_posts_return_to_the_page_they_came_from(self):
        self._as(ADMIN)
        with (
            patch.object(app_module, "validate_csrf", return_value=True),
            patch.object(app_module, "update_config"),
            patch.object(app_module, "create_web_user"),
        ):
            self.assertEqual("/settings?_anchor=messages", self.client.post("/config", data={"csrf_token": "t"}, follow_redirects=False).headers["location"])
            self.assertEqual(403, self.client.post("/ops/proxy/refresh", data={"csrf_token": "t"}, follow_redirects=False).status_code)
            self.assertEqual("/settings?_anchor=users", self.client.post("/admin/users/create", data={"csrf_token": "t", "username": "a", "password": "b"}, follow_redirects=False).headers["location"])

    def test_theme_follows_the_system_until_the_user_picks_one(self):
        base = (Path(app_module.TEMPLATES_DIR) / "base.html").read_text(encoding="utf-8")
        self.assertIn("viewport-fit=cover", base)
        self.assertIn("prefers-color-scheme: dark", base)
        self.assertNotIn('data-theme="dark"', base[: base.index("<head>")])
        shell = (Path(app_module.STATIC_DIR) / "app-shell.js").read_text(encoding="utf-8")
        self.assertIn("localStorage.removeItem(storageKey)", shell)

    def test_unused_stylesheet_is_gone(self):
        self.assertFalse((Path(app_module.STATIC_DIR) / "styles.css").exists())

    def test_bulk_send_stays_disabled_with_nothing_to_send(self):
        self._as(ADMIN)
        with patch("webui.ops.get_send_console_snapshot", return_value={"summary": {}, "accounts": []}), \
                patch("webui.v3view.tasks.manual_send_bucket", return_value="confirmed"):
            for path in ("/", "/settings"):
                with self.subTest(path=path):
                    page = self._get(path).text
                    self.assertNotIn('action="/ops/run-now"', page)
                    form = page.split('action="/ops/run-unsent"', 1)[1].split("</form>", 1)[0]
                    self.assertIn("disabled", form.split("<button", 1)[1].split(">", 1)[0])

    def test_wide_screens_center_the_page(self):
        css = (Path(app_module.STATIC_DIR) / "app.css").read_text(encoding="utf-8")
        rule = css[css.index(".page {"):]
        rule = rule[: rule.index("}")]
        self.assertIn("max-width: 1520px", rule)
        self.assertIn("margin-inline: auto", rule)

    def test_timeline_marks_the_current_minute_in_the_send_window(self):
        self._as(ADMIN)
        with patch("webui.v3view.datetime", wraps=datetime) as clock:
            clock.now.side_effect = lambda tz: datetime(2026, 10, 3, 14, 40, tzinfo=tz)
            page = self._get("/").text
        self.assertIn('10:00 – 18:00', page)
        self.assertIn('class="v3-rail-fill" style="width: 58.33%"', page)
        self.assertIn('class="v3-rail-now" style="left: 58.33%"><span>14:40</span>', page)

    def test_focus_ring_is_not_hidden_by_component_shadows(self):
        css = (Path(app_module.STATIC_DIR) / "app.css").read_text(encoding="utf-8")
        rule = css[css.index(":focus-visible {"):]
        rule = rule[: rule.index("}")]
        self.assertIn("outline: 2px solid var(--flame)", rule)
        self.assertNotIn("box-shadow", rule)
        self.assertIn(".fold > summary:focus-visible", css)

    def test_focused_controls_scroll_clear_of_the_phone_tab_bar(self):
        css = (Path(app_module.STATIC_DIR) / "app.css").read_text(encoding="utf-8")
        mobile = css[css.index("@media (max-width: 900px)"):]
        mobile = mobile[: mobile.index(".tabbar {")]
        self.assertIn("html { scroll-padding-top: 68px; scroll-padding-bottom: calc(92px + env(safe-area-inset-bottom)); }", mobile)
        # The section's own margin adds to the padding; together they keep the old 80px landing.
        self.assertIn(".settings-section { scroll-margin-top: 12px; }", mobile)
        narrow = css[css.index("@media (max-width: 1100px)"):]
        self.assertIn(".segment-button { min-height: 40px; }", narrow[: narrow.index("\n}") + 2])
        self.assertIn("html { scroll-padding: 8px; }", css)

    def test_focus_scrolls_strip_items_and_textareas_fully_into_view(self):
        script = (Path(app_module.STATIC_DIR) / "app.js").read_text(encoding="utf-8")
        handler = script[script.index('document.addEventListener("focusin"'):]
        handler = handler[: handler.index("\n  });")]
        self.assertIn('.settings-nav, .segmented-control', handler)
        self.assertIn('matches("textarea")', handler)
        self.assertIn('scrollIntoView({ block: "nearest", inline: "nearest" })', handler)
        # Only keyboard focus scrolls; clicks, taps and window refocus leave the page alone.
        self.assertIn("if (!focusFromTab", handler)
        self.assertIn('focusFromTab = event.key === "Tab"', script)
        self.assertIn('addEventListener("pointerdown", () => { focusFromTab = false; }', script)

    def test_global_scroll_padding_comes_before_the_phone_override(self):
        css = (Path(app_module.STATIC_DIR) / "app.css").read_text(encoding="utf-8")
        self.assertLess(css.index("html { scroll-padding: 8px; }"), css.index("@media (max-width: 900px)"))
        self.assertIn(".segmented-control, .settings-nav { scroll-padding-inline: 8px; }", css)
        # 8px padding + 16px margin keeps desktop anchors 24px from the top.
        self.assertIn(".settings-section { scroll-margin-top: 16px; }", css)


if __name__ == "__main__":
    unittest.main()



class GroupPickerLabelTests(unittest.TestCase):
    def test_group_picker_shows_name_with_full_id_in_brackets(self):
        js = (Path(__file__).resolve().parents[1] / 'webui' / 'static' / 'app.js').read_text(encoding='utf-8')
        self.assertIn("text.textContent=`${group.name}（${String(group.conversationId)}）`;", js)
        self.assertNotIn('· …', js)
