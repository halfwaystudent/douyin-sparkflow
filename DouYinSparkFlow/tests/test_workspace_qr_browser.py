"""Offline QR lifecycle checks using synthetic images and a paused clock."""

import unittest

from tests import test_workspace_lifecycle_browser as fixtures


class WorkspaceQrBrowserTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.fixture = fixtures.WorkspaceLifecycleBrowserTests()
        await self.fixture.asyncSetUp()
        self.addAsyncCleanup(self.fixture.asyncTearDown)
        self.page = self.fixture.page
        await self.page.add_script_tag(path=str(fixtures.STATIC / 'login-workspace-v4.js'))
        self.image = self.page.locator('[data-qr-img]')

    async def activate(self, ticket):
        await self.page.evaluate('value => setTicket(value)', ticket)
        await self.page.clock.run_for(501)

    async def test_close_then_reopen_gets_new_image(self):
        await self.activate(fixtures.TICKET)
        first = await self.image.get_attribute('src')
        self.assertTrue(first and first.startswith('blob:'))
        await self.activate('')
        self.assertTrue(await self.image.is_hidden())
        self.assertIsNone(await self.image.get_attribute('src'))
        await self.activate(fixtures.OTHER_TICKET)
        self.assertTrue(await self.image.is_visible())
        self.assertNotEqual(first, await self.image.get_attribute('src'))
        self.assertEqual([fixtures.TICKET, fixtures.OTHER_TICKET],
                         [r['headerTicket'] for r in await self.fixture.calls('/login-desktop/qr')])

    async def test_switch_ignores_late_reply_and_does_not_wait_for_it(self):
        await self.page.evaluate("pending['/login-desktop/qr']=[]; ignoreAbort=true")
        await self.activate(fixtures.TICKET)
        await self.page.evaluate("window.oldRequest=pending['/login-desktop/qr'].shift(); delete pending['/login-desktop/qr']")
        await self.activate(fixtures.OTHER_TICKET)
        current = await self.image.get_attribute('src')
        self.assertTrue(current and current.startswith('blob:'))
        await self.page.evaluate("oldRequest.resolve(new Response(screenBlob()))")
        await self.page.clock.run_for(501)
        self.assertEqual(current, await self.image.get_attribute('src'))
        self.assertEqual(2, len(await self.fixture.calls('/login-desktop/qr')))

    async def test_back_forward_restore_fetches_fresh_image(self):
        await self.activate(fixtures.TICKET)
        first = await self.image.get_attribute('src')
        await self.page.evaluate("window.dispatchEvent(new PageTransitionEvent('pagehide',{persisted:true}))")
        self.assertIsNone(await self.image.get_attribute('src'))
        await self.page.evaluate("window.dispatchEvent(new PageTransitionEvent('pageshow',{persisted:true}))")
        await self.page.clock.run_for(501)
        self.assertTrue(await self.image.is_visible())
        self.assertNotEqual(first, await self.image.get_attribute('src'))

    async def test_logged_in_qr_reply_stops_polling_until_ticket_changes(self):
        await self.page.evaluate("""() => {
          const prior = reply;
          window.reply = url => url === '/login-desktop/qr'
            ? jsonResponse({state:'qr_logged_in', logged_in:true, retryable:true}, {status:202})
            : prior(url);
        }""")
        await self.activate(fixtures.TICKET)
        await self.page.clock.run_for(31000)
        self.assertEqual(1, len(await self.fixture.calls('/login-desktop/qr')))
        self.assertIsNone(await self.image.get_attribute('src'))
        self.assertIn('正在识别', await self.page.locator('[data-qr-status]').inner_text())
        self.assertTrue(await self.page.locator('[data-v4-refresh]').is_disabled())
        await self.activate(fixtures.OTHER_TICKET)
        self.assertEqual(2, len(await self.fixture.calls('/login-desktop/qr')))

    async def test_qr_redirect_prompts_status_check_but_cannot_grant_save(self):
        await self.page.evaluate("""() => {
          serverWorkspace = activeWorkspace;
          window.readyForReview = false;
          const prior = reply;
          window.reply = url => {
            if (url === '/login-desktop/qr')
              return jsonResponse({state:'qr_logged_in', logged_in:true}, {status:202});
            if (url === '/login-desktop/status')
              return jsonResponse({workspace:serverWorkspace, logged_in:false,
                login_state:'unknown', review_ready:readyForReview});
            return prior(url);
          };
        }""")
        await self.page.add_script_tag(path=str(fixtures.STATIC / 'login-workspace.js'))
        await self.page.clock.run_for(1000)
        save = self.page.locator('.login-desktop-save')
        self.assertTrue(await save.is_hidden())
        self.assertIn('正在识别', await self.page.locator('[data-qr-status]').inner_text())
        await self.page.evaluate("readyForReview = true")
        await self.page.clock.run_for(4500)
        self.assertTrue(await save.is_visible())
        self.assertIn('核对', await self.page.locator('[data-qr-status]').inner_text())
        await self.page.evaluate("""() => {
          const prior = reply;
          window.reply = url => url === '/login-desktop/status'
            ? jsonResponse({workspace:serverWorkspace, logged_in:false,
                login_state:'unknown', verification_required:true}) : prior(url);
        }""")
        await self.page.clock.run_for(4500)
        self.assertTrue(await save.is_hidden())
        self.assertIn('验证', await self.page.locator('[data-qr-status]').inner_text())
        self.assertEqual([], await self.fixture.calls('/login-desktop/save'))
