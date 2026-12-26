"""Exercise the SaaS inner image control without a real IM service."""
import unittest
from unittest.mock import patch
from playwright.async_api import TimeoutError as PlaywrightTimeoutError
from core import friend_chat_guard, saas_group_guard, interactive_emoji
from tests import test_review_emoji_guards as fixture
from tests import test_native_confirmation as confirmation


class NativePicker(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixture.ReviewEmojiGuardsTests.asyncSetUp
    commit = fixture.ReviewEmojiGuardsTests.commit

    async def prepare(self, kind=1):
        await self.page.locator('#exact').evaluate('''n => {
          n.outerHTML = '<div id="outer" class="emojiEmojiItememojiItem">' +
            '<div id="action"><img width=32 height=32></div>' +
            '<div class="emojiEmojiItememojiItemDesc">续火花</div></div>';
          window.sent = 0;
          document.querySelector('#action').onclick = () => window.sent++;
        }''')
        await self.commit(kind)
        if kind == 1:
            row = self.page.locator('[data-e2e="conversation-item"]')
            self.assertTrue((await friend_chat_guard.select_friend(
                self.page, row, fixture.ACCOUNT, fixture.TARGET))[0])

    async def click(self):
        return await friend_chat_guard.click_interactive_emoji(
            self.page, fixture.ACCOUNT, fixture.TARGET, '续火花')

    async def test_inner_action_once(self):
        await self.prepare()
        self.assertTrue(await self.click())
        self.assertFalse(await self.click())
        self.assertEqual(await self.page.evaluate('window.sent'), 1)

    async def test_inner_action_in_bound_group(self):
        await self.prepare(2)
        self.assertTrue(await saas_group_guard.click_interactive_emoji(
            self.page, self.page.locator('#editor'), fixture.BOUND_ID, '续火花'))
        self.assertEqual(await self.page.evaluate('window.sent'), 1)

    async def test_ambiguous_disabled_and_missing_image_blocked(self):
        await self.prepare()
        for change in ['n.after(n.cloneNode(true))',
                       'n.nextElementSibling.remove(); n.setAttribute("aria-disabled", "true")',
                       'n.remove()']:
            await self.page.locator('#action').first.evaluate('n => {' + change + '}')
            self.assertFalse(await self.click())
        self.assertEqual(await self.page.evaluate('window.emojiClicks'), [])

    async def test_cleanup_timeout_preserves_receipt_and_does_not_blame_friends(self):
        with patch.object(interactive_emoji, 'dismiss_picker', side_effect=PlaywrightTimeoutError('Timeout 2500ms')):
            # The sender fixture internally mocks dismissal, so inject at the stage boundary.
            real = confirmation.tasks._run_browser_stage
            async def stage(name, operation, **kwargs):
                if name == 'emoji_close_picker':
                    operation.close()
                    raise PlaywrightTimeoutError('Timeout 2500ms')
                return await real(name, operation, **kwargs)
            with patch.object(confirmation.tasks, '_run_browser_stage', stage):
                status, user, _ = await confirmation.NativeConfirmation().attempt(confirmation.STRONG)
            self.assertEqual(status, 'sent')
            self.assertFalse(user.get('account_failure'))

    async def test_sticky_picker_closes_without_selecting_any_item(self):
        await self.prepare()
        await self.page.evaluate('''() => {
          const box = document.querySelector('[data-e2e="msg-input"]');
          const panel = document.querySelector('.componentsemojiemojiPanel');
          panel.hidden = true;
          box.insertAdjacentHTML('beforeend', '<div class="messageMsgInputinputAction"><svg class="messageMsgInputiconAction" width="20" height="20"></svg></div>');
          box.querySelector('svg').onclick = () => panel.hidden = !panel.hidden;
        }''')
        self.assertTrue(await interactive_emoji.open_picker(self.page, self.page.locator('#editor')))
        await interactive_emoji.dismiss_picker(self.page)
        self.assertEqual(await self.page.locator('.componentsemojiemojiPanel:visible').count(), 0)
        self.assertEqual(await self.page.evaluate('window.sent'), 0)

    async def test_overlay_blocks_tile(self):
        await self.prepare()
        await self.page.evaluate('''() => document.body.insertAdjacentHTML('beforeend',
            '<div style="position:fixed;inset:0;z-index:99"></div>')''')
        self.assertFalse(await self.click())
        self.assertEqual(await self.page.evaluate('window.sent'), 0)
