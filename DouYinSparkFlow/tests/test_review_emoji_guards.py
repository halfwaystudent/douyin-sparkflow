"""Offline Chromium coverage for atomic identity proof and native emoji clicks."""
import unittest
from unittest.mock import patch

from playwright.async_api import async_playwright

from core import friend_chat_guard, saas_group_guard


BOUND_ID = '7691234567890123420'
TARGET = 'fixture-chat'
ACCOUNT = {'target_uid_bindings': {TARGET: {'uid': '10001', 'secUid': 'demo-sec'}}}
LABEL = '比心'
HTML = '''
<div id="sub-app" class="im-saas-viewport">
  <div class="conversationFilterTagBarwrapper">
    <div class="conversationFilterTagBargroup">
      <span class="conversationFilterTagBargroupLabel">消息</span>
      <div class="conversationFilterTagBartagItem conversationFilterTagBartagItemActive">
        <span class="conversationFilterTagBartagItemLabel">群聊</span>
      </div>
    </div>
  </div>
  <div data-e2e="conversation-item" class="conversationConversationItemcurConversation">
    <span class="conversationConversationItemtitle">fixture-chat</span>
  </div>
  <div class="RightPanelHeaderconvHeader">
    <span class="RightPanelHeadertitle">fixture-chat</span>
  </div>
  <div data-e2e="msg-input">
    <div id="editor" contenteditable="true"></div>
  </div>
</div>
<div class="semi-portal"><div class="componentsemojiim-saas-modal"><div role="dialog">
    <div class="componentsemojiemojiPanel">
      <div class="componentsemojitabPanel">
        <button class="emojiEmojiItememojiItem" type="button" id="exact">
          <span class="emojiEmojiItememojiItemDesc">比心</span>
        </button>
        <button class="emojiEmojiItememojiItem" type="button" id="prefix">
          <span class="emojiEmojiItememojiItemDesc">比心一下</span>
        </button>
      </div>
    </div>
</div></div></div>
'''
COMMIT = r"""({type, shortId}) => {
  const conversation = {type, shortId, peerUserId:'10001', secUid:'demo-sec'};
  const root = {stateNode:{}, return:null};
  root.stateNode.current = root;
  const host = (selector, memoizedProps) => {
    const node = document.querySelector(selector);
    const fiber = {stateNode:node, return:root, memoizedProps};
    node.__reactFiber$fixture = fiber;
    return fiber;
  };
  root.child = host('[data-e2e="conversation-item"]', {conversation});
  const header = root.child.sibling = host('.RightPanelHeaderconvHeader', {curConversation:conversation});
  header.sibling = host('#editor', {curConversation:conversation});
  window.emojiClicks = [];
  window.__sparkflowEmojiPicker = {input: document.querySelector('#editor'), panel: document.querySelector('.componentsemojiemojiPanel')};
  document.querySelector('.componentsemojiemojiPanel').addEventListener('click', event => {
    window.emojiClicks.push(event.target.id);
  });
}"""


class ReviewEmojiGuardsTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        playwright = await async_playwright().start()
        self.addAsyncCleanup(playwright.stop)
        browser = await playwright.chromium.launch(args=['--no-sandbox', '--disable-dev-shm-usage'])
        self.addAsyncCleanup(browser.close)
        context = await browser.new_context(offline=True)
        await context.route('**/*', lambda route: route.abort())
        self.page = await context.new_page()
        await self.page.set_content(HTML)

    async def commit(self, kind):
        await self.page.evaluate(COMMIT, {'type': kind, 'shortId': BOUND_ID})

    async def clicks(self):
        return await self.page.evaluate('window.emojiClicks')

    async def test_picker_anchor_rejects_portal_replacement(self):
        await self.commit(1)
        row = self.page.locator('[data-e2e="conversation-item"]')
        self.assertTrue((await friend_chat_guard.select_friend(self.page, row, ACCOUNT, TARGET))[0])
        await self.page.locator('.componentsemojiemojiPanel').evaluate('panel => panel.replaceWith(panel.cloneNode(true))')
        self.assertFalse(await friend_chat_guard.click_interactive_emoji(self.page, ACCOUNT, TARGET, LABEL))
        self.assertEqual(await self.clicks(), [])

    async def test_friend_requires_selection_and_current_committed_pane(self):
        await self.commit(1)
        click = friend_chat_guard.click_interactive_emoji
        self.assertFalse(await click(self.page, ACCOUNT, TARGET, LABEL))
        row = self.page.locator('[data-e2e="conversation-item"]')
        self.assertEqual(await friend_chat_guard.select_friend(self.page, row, ACCOUNT, TARGET), (True, ''))
        await self.page.evaluate(r"""() => {
          const fiber = document.querySelector('#editor').__reactFiber$fixture;
          window.correctConversation = fiber.memoizedProps.curConversation;
          fiber.memoizedProps.curConversation = {...window.correctConversation, secUid:'other-sec'};
        }""")
        self.assertFalse(await click(self.page, ACCOUNT, TARGET, LABEL))
        self.assertEqual(await self.clicks(), [])
        await self.page.evaluate(r"""() => {
          document.querySelector('#editor').__reactFiber$fixture.memoizedProps.curConversation = window.correctConversation;
        }""")
        with patch.object(self.page, 'evaluate', wraps=self.page.evaluate) as evaluate:
            self.assertTrue(await click(self.page, ACCOUNT, TARGET, LABEL))
            evaluate.assert_awaited_once()
        self.assertFalse(await click(self.page, ACCOUNT, TARGET, LABEL))
        self.assertEqual(await self.clicks(), ['exact'])
        self.assertFalse(await friend_chat_guard.dispatch_was_allowed(self.page))

    async def test_group_requires_bound_editor_and_unique_visible_exact_item(self):
        await self.commit(2)
        click = saas_group_guard.click_interactive_emoji
        editor = self.page.locator('#editor')
        self.assertFalse(await click(self.page, None, BOUND_ID, LABEL))
        self.assertFalse(await click(self.page, editor, '7691234567890123421', LABEL))
        self.assertFalse(await click(self.page, self.page.locator('#exact'), BOUND_ID, LABEL))
        await self.page.locator('.conversationFilterTagBartagItem').evaluate(
            "tag => tag.classList.remove('conversationFilterTagBartagItemActive')"
        )
        self.assertFalse(await click(self.page, editor, BOUND_ID, LABEL))
        await self.page.locator('.conversationFilterTagBartagItem').evaluate(
            "tag => tag.classList.add('conversationFilterTagBartagItemActive')"
        )
        await self.page.locator('#exact').evaluate("item => {const copy = item.cloneNode(true); copy.id = 'duplicate'; item.after(copy);}")
        self.assertFalse(await click(self.page, editor, BOUND_ID, LABEL))
        await self.page.locator('#duplicate').evaluate('item => item.hidden = true')
        await self.page.locator('#exact').evaluate('item => item.hidden = true')
        self.assertFalse(await click(self.page, editor, BOUND_ID, LABEL))
        self.assertEqual(await self.clicks(), [])
        await self.page.locator('#exact').evaluate('item => item.hidden = false')
        with patch.object(self.page, 'evaluate', wraps=self.page.evaluate) as evaluate:
            self.assertTrue(await click(self.page, editor, BOUND_ID, LABEL))
            evaluate.assert_awaited_once()
        self.assertEqual(await self.clicks(), ['exact'])
        self.assertFalse(await saas_group_guard.dispatch_was_allowed(self.page))
