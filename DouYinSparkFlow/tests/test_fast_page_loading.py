import asyncio
from pathlib import Path
import unittest
from unittest.mock import patch

from playwright.async_api import async_playwright

from tests import test_webui_pages as fixtures
from tests import test_shared_security as shared
from webui import app as app_module, ops, v3view


class TemplateReadTests(unittest.TestCase):
    def test_template_does_not_repeat_live_session_lookup_for_each_header_field(self):
        fixture = shared.SharedConsoleTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        client = fixture.login()
        original = app_module.current_principal
        with patch.object(app_module, "current_principal", wraps=original) as calls:
            response = client.get("/accounts")
        self.assertEqual(200, response.status_code)
        # Includes route authorization and independently scoped data reads.
        # Template fields reuse one fresh result; write-time checks stay live.
        self.assertLessEqual(calls.call_count, 6)


class AsyncIconLoadingTests(unittest.IsolatedAsyncioTestCase):
    async def test_dashboard_refresh_matches_accounts_after_reordering(self):
        accounts = [
            {"account_ref": ref, "unique_id": ref, "username": ref, "targets": ["friend"]}
            for ref in ("first", "second")
        ]
        with patch.object(ops, "get_userData", return_value=accounts), \
                patch.object(ops, "_normalize_send_window", return_value={"enabled": False}), \
                patch.object(ops, "get_schedule_snapshot", return_value={}), \
                patch.object(ops, "task_run_lock_status", return_value={"running": False}), \
                patch.object(v3view.personal_streak, "unified_schedule_enabled", return_value=False), \
                patch.object(v3view.tasks, "manual_send_bucket", return_value=None):
            snapshot = ops.get_send_console_snapshot()
            view = v3view.dashboard_view(accounts, snapshot, {}, False)
            payload = ops.get_overview_snapshot()
        payload["accounts"].reverse()
        payload["accounts"][0]["confirmed"] = 1
        payload["summary"]["confirmed"] = 1
        html = app_module.templates.env.get_template("dashboard.html").render(
            today_view=view, accounts=accounts, ops={"send_console": snapshot, "task_lock": {}},
            principal={"username": "demo", "role": "admin"}, is_admin=True, csrf_token="fixture",
        )
        async with async_playwright() as runtime:
            browser = await runtime.chromium.launch()
            try:
                page = await browser.new_page()
                await page.route("**/*", lambda route: route.abort())
                await page.set_content(html)
                await page.evaluate("p => {window.fetch = async () => ({ok:true, json:async () => p})}", payload)
                await page.add_script_tag(path=str(Path(app_module.STATIC_DIR) / "console.js"))
                await page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
                await page.wait_for_function(
                    """() => document.querySelector('[data-score]').textContent === '1 / 2'
                        || document.querySelector('[data-fresh]').textContent.includes('刷新')""", timeout=3000)
                self.assertEqual("已完成 1/1", await page.locator('[data-ref="second"] [data-result]').text_content())
                self.assertEqual("已确认 0/1", await page.locator('[data-ref="first"] [data-result]').text_content())
                self.assertEqual("1", await page.locator('[role="progressbar"]').get_attribute("aria-valuenow"))
                self.assertEqual("50%", await page.locator(".lite-progress div").evaluate("e => e.style.width"))
            finally:
                await browser.close()

    async def test_slow_icon_download_does_not_hold_page_interaction(self):
        fixture = fixtures.RedesignedPagesTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture._as(fixtures.ADMIN)
        runtime = await async_playwright().start()
        browser = await runtime.chromium.launch()
        page = await browser.new_page()
        released = asyncio.Event()
        requested = asyncio.Event()

        async def respond(route):
            url = route.request.url
            if not url.startswith("http://sparkflow.test/"):
                return await route.abort()
            if "/static/icons.js" in url:
                requested.set()
                await released.wait()
            response = fixture.client.get(url.replace("http://sparkflow.test", ""), follow_redirects=False)
            headers = {key: value for key, value in response.headers.items() if key not in {"content-length", "content-encoding"}}
            await route.fulfill(status=response.status_code, headers=headers, body=response.content)

        await page.route("**/*", respond)
        try:
            await asyncio.wait_for(page.goto("http://sparkflow.test/accounts", wait_until="domcontentloaded"), timeout=5)
            await asyncio.wait_for(requested.wait(), timeout=2)
            self.assertTrue(await page.evaluate("typeof window.lucide === 'undefined'"))
            # Account selection must work while the optional icon library is pending.
            second = page.locator('[data-acct-select="ref-2"]')
            self.assertTrue(await page.locator('[data-acct-panel="ref-2"]').is_hidden())
            await second.click(timeout=3000)
            self.assertEqual("true", await second.get_attribute("aria-current"))
            self.assertTrue(await page.locator('[data-acct-panel="ref-2"]').is_visible())
            self.assertTrue(await page.locator('[data-acct-panel="ref-1"]').is_hidden())
            released.set()
            await page.wait_for_function("document.querySelectorAll('svg.lucide').length > 0")
        finally:
            released.set()
            await browser.close()
            await runtime.stop()
