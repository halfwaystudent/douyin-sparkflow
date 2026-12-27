"""Account-scoped setup and first-time binding contracts (no external services)."""

from html import unescape
from pathlib import Path
import tempfile
import os
import re
import unittest
from unittest.mock import AsyncMock, Mock, patch

from fastapi.testclient import TestClient

from core import personal_streak
from core.identity import bind_identity
from tests import test_async_save_browser as browser_fixtures
from tests import test_shared_security as fixtures
from tests.auth_helpers import login_form
from utils import config
from webui import app as app_module, login_lock, passkeys, registration, users


ALICE = {"username": "alice", "role": "user"}
NEW_PASSWORD = "Start-setup-fixture-2026!"


class AccountSetupTests(unittest.TestCase):
    def setUp(self):
        fixture = fixtures.SharedConsoleTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.fixture = fixture
        self.client = fixture.login()
        self.csrf = fixture.token(self.client)
        self.accounts = config.get_userData(force_reload=True)

    def configure_accounts(self):
        # Two selectable records share the same historical ID. The guide must
        # use the persistent account ref for the editor and not the old ID.
        primary = self.accounts[0]
        primary.update(cookies=[{"name": "sessionid", "value": "local-fixture"}], targets=["好友甲"])
        bind_identity(primary, {"uid": "111"}, "fixture")
        alternate = dict(primary, account_ref="a3", username="Alice disabled account", enabled=False, targets=[])
        self.accounts.append(alternate)
        config.save_userData(self.accounts)
        users.update_web_user("alice", append_account_ref="a3")
        return primary, alternate

    def save_plan(self, ref=None):
        return personal_streak.save_preferences(ALICE, enabled=False, at_time="18:00", timezone_name="Asia/Shanghai",
                                                messages=["独立发送内容"], account_ref=ref)

    def test_account_override_unblocks_only_matching_guide_and_manual_scope(self):
        primary, alternate = self.configure_accounts()
        alternate["targets"] = ["好友乙"]
        config.save_userData(self.accounts)
        self.save_plan(primary["account_ref"])

        page = self.client.get("/setup?account_ref=a1&step=4")
        self.assertIn("第 4 步，共 4 步", page.text)
        self.assertIn("Alice disabled account（已停用）", page.text)
        self.assertNotIn("Bob account", page.text)
        alternate_page = self.client.get("/setup?account_ref=a3&step=4")
        self.assertIn("第 3 步，共 4 步", alternate_page.text)
        self.assertIn('href="/preferences/streak?account_ref=a3"', alternate_page.text)

        with patch.object(app_module, "run_task_now", return_value=17) as run:
            missing = self.client.post("/ops/run-now", data={"csrf_token": self.csrf, "account_ref": "a3"}, follow_redirects=False)
            foreign = self.client.post("/ops/run-now", data={"csrf_token": self.csrf, "account_ref": "a2"}, follow_redirects=False)
            self.assertEqual("/preferences/streak?account_ref=a3", missing.headers["location"])
            self.assertEqual(403, foreign.status_code)
            run.assert_not_called()
            configured = self.client.post("/ops/run-now", data={"csrf_token": self.csrf, "account_ref": "a1"}, follow_redirects=False)
            self.assertEqual("/ops/send-console", configured.headers["location"])
            run.assert_called_once_with(force_all=False, account_refs=["a1"])
        self.save_plan()  # Legacy plans still apply to a sibling without an override.
        legacy = self.client.get("/setup?account=a3&step=4")
        self.assertIn("第 4 步，共 4 步", legacy.text)
        self.assertIn("这个抖音账号已停用", legacy.text)

    def test_paused_account_plan_without_global_template_completes_only_setup(self):
        self.configure_accounts()
        empty = {"messageTemplate": "", "sendStrategy": {"messageVariants": []}, "happyNewYear": {"enabled": False}}
        personal_streak.save_preferences(ALICE, account_ref="a1", enabled=False, at_time="18:00",
                                         timezone_name="Asia/Shanghai", messages=[], template_mode="global")
        with patch("utils.config.get_config", return_value=empty), patch.object(app_module, "get_config", return_value=empty), \
                patch.object(app_module, "run_task_now") as run:
            page = self.client.get("/setup?account_ref=a1&step=4")
            self.assertIn("第 4 步，共 4 步", page.text)
            self.assertIn("发送前请先设置全局默认消息", page.text)
            response = self.client.post("/ops/run-now", data={"csrf_token": self.csrf, "account_ref": "a1"}, follow_redirects=False)
            self.assertEqual("/preferences/streak?account_ref=a1", response.headers["location"])
            run.assert_not_called()

    def test_target_button_and_stale_finish_preserve_the_exact_ref(self):
        primary, alternate = self.configure_accounts()
        target_step = self.client.get("/setup?restart=1&account_ref=a3")
        self.assertIn('href="/accounts?_anchor=account-a3"', target_step.text)
        self.assertNotIn('href="/accounts?_anchor=account-111">选择好友或群', target_step.text)
        self.save_plan("a1")
        page = self.client.get("/setup?account_ref=a1&step=4")
        fields = ("csrf_token", "account_ref", "binding_revision", "setup_run_token", "setup_account_scoped")
        form = {field: unescape(re.search(r'name="' + field + r'" value="([^"]*)"', page.text).group(1)) for field in fields}
        self.client.get("/setup?account_ref=a3")  # Another tab changed session selection.
        primary["targets"] = []
        config.save_userData(self.accounts)
        response = self.client.post("/setup/finish", data=form, follow_redirects=False)
        self.assertEqual("/setup?step=2&account_ref=a1", response.headers["location"])
        self.assertIn("正在设置「Alice account」", self.client.get(response.headers["location"]).text)

    def test_passkey_login_uses_same_accountless_landing_but_preserves_existing_home(self):
        users.create_web_user("without-account", NEW_PASSWORD)
        store = Mock()
        with patch.dict(os.environ, {"SPARKFLOW_PASSKEY_RP_ID": "testserver", "SPARKFLOW_PASSKEY_ORIGIN": "https://testserver"}), \
                patch.object(app_module, "PasskeyStore", return_value=store):
            application = app_module.create_app()
        for username, expected in (("without-account", "/setup"), ("alice", "/"), ("owner", "/")):
            with self.subTest(username=username):
                store.finish.return_value = passkeys.login_identity(username)
                client = TestClient(application)
                response = client.post("/auth/passkeys/verify", data={"challenge_id": "offline-fixture", "credential": "{}"})
                self.assertEqual({"ok": True, "redirect": expected}, response.json())
                flag = 'data-setup-in-progress="' + ("1" if expected == "/setup" else "0") + '"'
                self.assertIn(flag, client.get("/login-workspace").text)

    def test_registration_login_workspace_binding_and_target_save_return_to_new_account(self):
        registration.configure("public", False, 100)
        client = TestClient(self.fixture.application)
        page = client.get("/register")
        csrf = re.search(r'name="csrf_token" value="([^"]+)"', page.text).group(1)
        registration_result = client.post("/register", data={"username": "new-owner", "password": NEW_PASSWORD,
                                                             "confirm_password": NEW_PASSWORD, "csrf_token": csrf}, follow_redirects=False)
        self.assertEqual("/login", registration_result.headers["location"])
        login = client.post("/login", data=login_form(client, "new-owner", NEW_PASSWORD), follow_redirects=False)
        self.assertEqual("/setup", login.headers["location"])
        self.assertIn('href="/login-workspace"', client.get("/setup").text)
        self.assertIn('data-setup-in-progress="1"', client.get("/login-workspace").text)

        csrf = self.fixture.token(client)
        exported = {"username": "New scoped account", "cookies": [{"name": "sessionid", "value": "local-fixture"}]}
        trusted = {"uid": "78901", "source": app_module.account_identity.IDENTITY_SOURCE, "version": 1}

        def desktop(path, **kwargs):
            return {"ok": True, "result": exported} if path == "/export" else {"ok": True}

        with (tempfile.TemporaryDirectory() as directory,
              patch.object(login_lock, "LOCK_PATH", Path(directory) / "workspace.json"),
              patch.object(app_module, "call_login_desktop", side_effect=desktop),
              patch.object(app_module.account_identity, "fetch_trusted_identity", return_value=trusted),
              patch.object(app_module, "verify_account_session", new=AsyncMock())):
            opened = client.post("/login-desktop/open", data={"csrf_token": csrf, "mode": "add"})
            self.assertEqual(200, opened.status_code, opened.text)
            ticket = opened.json()["workspace"]["ticket"]
            saved = client.post("/login-desktop/save", data={"csrf_token": csrf, "ticket": ticket})
        self.assertEqual(200, saved.status_code, saved.text)
        account = saved.json()["account"]
        ref = account["account_ref"]
        self.assertEqual([ref], users.find_web_user("new-owner")["account_refs"])
        target_step = client.get("/setup")
        self.assertIn("第 2 步，共 4 步", target_step.text)
        self.assertIn(f'href="/accounts?_anchor=account-{ref}"', target_step.text)
        account_row = next(row for row in config.get_userData(force_reload=True) if row["account_ref"] == ref)
        targets = client.post(f"/accounts/{account['unique_id']}/update", data={"csrf_token": csrf, "account_ref": ref,
                             "login_generation": account["login_generation"], "edit_revision": app_module.account_edit_revision(account_row),
                             "username": account["username"], "targets": "离线好友", "enabled": "on"}, follow_redirects=False)
        self.assertEqual(f"/accounts?_anchor=account-{ref}", targets.headers["location"])
        self.assertIn(f'href="/preferences/streak?account_ref={ref}"', client.get("/setup").text)


class AccountSetupWorkspaceBrowserTests(unittest.IsolatedAsyncioTestCase):
    async def test_confirmed_qr_receipt_next_and_plan_use_the_saved_ref(self):
        workspace = browser_fixtures.fixtures.WorkspaceLifecycleBrowserTests()
        await workspace.asyncSetUp()
        self.addAsyncCleanup(workspace.asyncTearDown)
        page = workspace.page
        await page.evaluate(browser_fixtures.ASYNC_SAVE)
        await page.evaluate("""() => {
            document.querySelector('#login-desktop-controls').dataset.setupInProgress = '1';
            savedResult.account.account_ref = 'account-selected-not-uid';
            saveState = 'done';
        }""")
        await workspace.app()
        await workspace.open(logged_in=True)
        await page.locator(".login-desktop-save").click()
        await page.wait_for_function("document.querySelector('[data-binding-result-title]').textContent === '账号已保存'")
        self.assertEqual("/setup?account_ref=account-selected-not-uid", await page.locator("[data-binding-next]").get_attribute("href"))
        self.assertEqual("/preferences/streak?account_ref=account-selected-not-uid", await page.locator("[data-binding-preferences]").get_attribute("href"))
