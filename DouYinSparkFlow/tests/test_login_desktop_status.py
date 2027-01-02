"""Status polling from a synthetic creator page; no real login or profile."""
import asyncio
import unittest
from unittest.mock import AsyncMock, patch

from playwright.async_api import async_playwright

import login_desktop_server as desktop
from core import login


class DesktopStatusTests(unittest.IsolatedAsyncioTestCase):
    HOME = """
        <header class="header"><img class="avatar" width="32" height="32"
          src="data:image/gif;base64,R0lGODlhAQABAIAAAAAAAP///ywAAAAAAQABAAACAUwAOw=="></header>
        <nav class="navigation">首页 内容管理 数据中心</nav>
        <aside>风险提示 绑定手机 实名认证 退出登录</aside>
        <div role="dialog">欢迎使用新版首页 <button>下一步</button><button>跳过</button></div>
    """

    async def home(self, extra=""):
        await self.page.evaluate("history.replaceState(null, '', '/creator-micro/home')")
        await self.page.set_content(self.HOME + extra)

    async def test_tour_and_security_navigation_allow_review_only(self):
        await self.home('<article>访客 抖音号：other123</article>')
        result = await self.manager.status()
        self.assertEqual('unknown', result['login_state'])
        self.assertTrue(result.get('review_ready'))
        self.assertFalse(result['logged_in'] or result['unique_id'] or result['username'])
        await self.page.set_content('<main>首页 内容管理 数据中心</main>')
        self.assertFalse((await self.manager.status()).get('review_ready'))

    async def test_visible_account_region_and_later_challenge(self):
        await self.home('<div class="user-info"><span class="nickname">测试号</span>'
                        '<span>抖音号：demo123</span></div>')
        result = await self.manager.status()
        self.assertTrue(result['logged_in'])
        self.assertEqual(('测试号', '123'), (result['username'], result['unique_id']))
        for html in ('<div role="dialog">安全验证</div>', '<input type="password">',
                     '<button>扫码登录</button>', '<div class="captcha">请完成验证</div>'):
            with self.subTest(html=html):
                await self.page.evaluate("html => document.body.insertAdjacentHTML('beforeend',html)", html)
                state = await self.manager.status()
                self.assertFalse(state.get('review_ready') or state['logged_in'])
                self.assertTrue(state.get('verification_required') or state['login_state'] == 'logged_out')
                await self.page.evaluate("document.body.lastElementChild.remove()")

    async def test_redesigned_home_reads_only_the_owner_header(self):
        await self.home("""
            <main class="creator-home-redesign container-example">
              <div class="header-example">
                <div class="left-example"><span class="name-example">创作者</span></div>
                <div class="unique_id-example">抖音号：owner567</div>
                <div class="signature-example">昵称以外的签名</div>
              </div>
              <article>访客 抖音号：other123</article>
            </main>""")
        status = await self.manager.status()
        self.assertEqual(('创作者', '567'), (status['username'], status['unique_id']))
        await self.page.evaluate("document.querySelector('.name-example').remove()")
        status = await self.manager.status()
        self.assertTrue(status.get("review_ready"))
        self.assertFalse(status['logged_in'] or status['username'])

    async def test_poll_does_not_block_pointer_or_duplicate_inflight_read(self):
        token = 'fixture-ticket-for-test'
        await self.manager.interaction.bind(self.context, token)
        entered, resume = asyncio.Event(), asyncio.Event()
        reads = []

        async def pending(*args, **kwargs):
            reads.append(1)
            entered.set()
            await resume.wait()
            raise login.LoginIdentityPending()

        with patch.object(login, '_read_page_identity', pending):
            first = asyncio.create_task(self.manager.status())
            await asyncio.wait_for(entered.wait(), 1)
            second = asyncio.create_task(self.manager.status())
            try:
                action = dict(type='pointer', phase='move', x=1, y=1)
                result = await asyncio.wait_for(self.manager.interact(token, action), 0.8)
                self.assertTrue(result['ok'])
            finally:
                resume.set()
                results = await asyncio.gather(first, second)
            self.assertEqual(1, len(reads))
            self.assertEqual(results[0], results[1])

    async def test_slow_frame_does_not_block_pointer_or_home_status(self):
        token = 'fixture-ticket-for-test'
        await self.home()
        await self.manager.interaction.bind(self.context, token)
        entered, resume = asyncio.Event(), asyncio.Event()

        async def slow_frame(page):
            entered.set()
            await resume.wait()
            return b'jpeg'

        with patch.object(self.manager.interaction, '_capture_viewport', slow_frame):
            frame = asyncio.create_task(self.manager.interact(token))
            try:
                await asyncio.wait_for(entered.wait(), 1)
                action = dict(type='pointer', phase='move', x=1, y=1)
                result = await asyncio.wait_for(self.manager.interact(token, action), 0.8)
                self.assertTrue(result['ok'])
                self.assertTrue((await self.manager.status()).get('review_ready'))
            finally:
                resume.set()
                await frame

    async def test_frame_is_discarded_when_active_page_changes(self):
        token = 'fixture-ticket-for-test'
        await self.manager.interaction.bind(self.context, token)

        async def change_page(page):
            self.manager.page = await self.context.new_page()
            return b'old-frame'

        with patch.object(self.manager.interaction, '_capture_viewport', change_page):
            with self.assertRaises(desktop.InteractionError) as error:
                await self.manager.interact(token)
            self.assertEqual(423, error.exception.status)

    async def asyncSetUp(self):
        self.pw = await async_playwright().start()
        self.addAsyncCleanup(self.pw.stop)
        self.browser = await self.pw.chromium.launch(args=['--disable-dev-shm-usage'])
        self.addAsyncCleanup(self.browser.close)
        self.context = await self.browser.new_context()
        self.page = await self.context.new_page()
        self.page_body = '<button>扫码登录</button><img alt="二维码">'
        await self.context.route('**/*', self._serve)
        await self.page.goto(desktop.REMOTE_LOGIN_URL)
        self.manager = desktop.LoginDesktopManager()
        self.manager.context = self.context
        self.manager.page = self.page

    async def _serve(self, route):
        if route.request.url == desktop.REMOTE_LOGIN_URL and route.request.is_navigation_request():
            await route.fulfill(content_type='text/html; charset=utf-8', body=self.page_body)
        else:
            await route.abort()

    async def test_visible_qr_is_logged_out_not_an_error(self):
        with patch.object(desktop.logger, 'warning') as warning:
            status = await self.manager.status()
        self.assertTrue(status['running'])
        self.assertFalse(status['logged_in'])
        self.assertEqual(status['login_state'], 'logged_out')
        self.assertTrue(status['login_state_known'])
        warning.assert_not_called()

    async def test_loading_page_remains_unknown_without_spurious_warning(self):
        await self.page.set_content('<main id="root"></main>')
        with patch.object(desktop.logger, 'warning') as warning:
            status = await self.manager.status()
        self.assertEqual(status['login_state'], 'unknown')
        self.assertFalse(status['login_state_known'])
        warning.assert_not_called()

    async def test_loading_result_is_not_cached_after_the_qr_appears(self):
        await self.page.set_content('<main id="root"></main>')
        self.assertEqual((await self.manager.status())['login_state'], 'unknown')
        await self.page.set_content('<button>扫码登录</button>')
        self.assertEqual((await self.manager.status())['login_state'], 'logged_out')

    async def test_busy_page_returns_unknown_instead_of_cached_logout(self):
        self.assertEqual((await self.manager.status())['login_state'], 'logged_out')
        async with self.manager._page_operation_lock:
            self.assertEqual((await self.manager.status())['login_state'], 'unknown')

    async def test_same_url_after_ticket_handoff_never_returns_previous_identity(self):
        await self.manager.interaction.bind(self.context, 'first-workspace-ticket')
        with patch.object(desktop, 'wait_for_logged_in_identity', return_value=('123', 'previous')):
            self.assertTrue((await self.manager.status())['logged_in'])
        await self.manager.interaction.bind(self.context, 'second-workspace-ticket')
        status = await self.manager.status()
        self.assertEqual('logged_out', status['login_state'])
        self.assertFalse(status['username'] or status['unique_id'])

    async def test_identity_status_does_not_read_cookies(self):
        await self.page.set_content('<main id="card"><span id="name">测试号</span><span id="uid">抖音号：10001</span></main>')
        with patch.object(login, 'READY_SELECTOR', '#card'), \
             patch.dict(login.XPATHS, {'unique_id': '#uid', 'name': '#name'}), \
             patch.object(self.context, 'cookies', AsyncMock(side_effect=AssertionError('cookie read'))):
            status = await self.manager.status()
        self.assertTrue(status['logged_in'])
        self.assertEqual((status['username'], status['unique_id']), ('测试号', '10001'))


class DesktopStatusDiagnosticsTests(unittest.IsolatedAsyncioTestCase):
    async def test_unexpected_poll_error_records_safe_type_and_frame(self):
        from types import SimpleNamespace
        manager = desktop.LoginDesktopManager()
        manager.page = SimpleNamespace(url=desktop.REMOTE_LOGIN_URL, is_closed=lambda: False)
        manager.context = SimpleNamespace(_impl_obj=SimpleNamespace())

        async def simulated_browser_failure(*args, **kwargs):
            raise RuntimeError('private-marker-that-must-not-be-logged')

        with patch.object(login, '_read_page_identity', simulated_browser_failure), \
             self.assertLogs(desktop.logger, level='WARNING') as caught:
            status = await manager.status()
        self.assertEqual(status['login_state'], 'unknown')
        messages = '\n'.join(caught.output)
        self.assertIn('RuntimeError', messages)
        self.assertIn('simulated_browser_failure', messages)
        self.assertNotIn('private-marker', messages)

    async def test_deadline_cancels_slow_passive_probe_and_releases_operation_lock(self):
        from types import SimpleNamespace
        manager = desktop.LoginDesktopManager()
        manager.page = SimpleNamespace(url=desktop.REMOTE_LOGIN_URL, is_closed=lambda: False)
        manager.context = SimpleNamespace(_impl_obj=SimpleNamespace())
        entered = asyncio.Event()
        stopped = asyncio.Event()

        async def suspended(*args, **kwargs):
            try:
                entered.set()
                await asyncio.Future()
            finally:
                stopped.set()

        with patch.object(login, '_read_page_identity', suspended), \
             patch.object(desktop, 'STATUS_PROBE_SECONDS', 0.05, create=True):
            result = await asyncio.wait_for(manager.status(), 0.5)
        self.assertTrue(entered.is_set() and stopped.is_set())
        self.assertEqual(result['login_state'], 'unknown')
        self.assertFalse(manager._page_operation_lock.locked())
