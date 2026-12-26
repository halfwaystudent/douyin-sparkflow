import unittest
from playwright.async_api import async_playwright

SPECIAL_NAME = '\u200d     \u200d'
G_HTML = """<div id="sub-app">
<ul><li class="semi-list-item active-demo" data-user-id="10001" data-conversation-id="7691234567890123401"><span class="item-header-name-demo">SPECIAL_SLOT</span></li>
<li class="semi-list-item" data-user-id="10002" data-conversation-id="7691234567890123402"><span class="item-header-name-demo">其他好友</span></li></ul>
<div class="box-header-demo" data-user-id="10001" data-conversation-id="7691234567890123401">SPECIAL_SLOT</div>
<div contenteditable="true" data-user-id="10001" data-conversation-id="7691234567890123401">synthetic</div></div>
<script>window.sent=0;window.clicked=0;
for (const row of document.querySelectorAll('li')) row.querySelector('span').onclick=()=>{window.clicked++;for(const r of document.querySelectorAll('li'))r.classList.remove('active-demo');row.classList.add('active-demo')};
document.querySelector('[contenteditable]').addEventListener('keydown',e=>{if(e.key==='Enter'&&!e.defaultPrevented)window.sent++});</script>"""

PANE_SETUP = r"""() => {
 const root={stateNode:{},return:null};root.stateNode.current=root;
 const provider={tag:10,type:{_context:{}},return:root,memoizedProps:{value:{conversation:{
   shortId:'7691234567890123401',secUid:'demo-sec-A'}}}};
 const host=node=>{const f={stateNode:node,return:provider,memoizedProps:{}};node.__reactFiber$test=f;return f;};
 const header=host(document.querySelector('[class*=box-header-]'));
 const input=host(document.querySelector('[contenteditable]'));
 root.child=provider;provider.child=header;header.sibling=input;
 window.paneProvider=provider;
}"""


class Issue72GuardIdentityModeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.pw = await async_playwright().start()
        self.browser = await self.pw.chromium.launch(args=['--no-sandbox', '--disable-dev-shm-usage'])
        self.page = await self.browser.new_page()
        await self.page.route('**/*', lambda route: route.abort())
        html = G_HTML.replace('SPECIAL_SLOT', SPECIAL_NAME)
        await self.page.set_content(html)
        await self.page.evaluate(PANE_SETUP)
        self.acct = {'target_uid_bindings': {SPECIAL_NAME: {'uid': '10001', 'secUid': 'demo-sec-A'}}}

    async def asyncTearDown(self):
        await self.browser.close()
        await self.pw.stop()

    async def test_special_name_selects_and_verifies_even_with_remark_header(self):
        from core import friend_chat_guard as guard
        row0 = self.page.locator('li').nth(0)
        ok, reason = await guard.select_friend(self.page, row0, self.acct, SPECIAL_NAME)
        self.assertTrue(ok, (ok, reason))
        await self.page.evaluate("document.querySelector('.box-header-demo').textContent = '备注显示名完全不同'")
        v_ok, v_reason = await guard.verify_friend(self.page, self.acct, SPECIAL_NAME, arm=True)
        self.assertTrue(v_ok, (v_ok, v_reason))

    async def test_identity_mode_never_clicks_wrong_uid_row(self):
        from core import friend_chat_guard as guard
        wrong_row = self.page.locator('li').nth(1)
        ok, _ = await guard.select_friend(self.page, wrong_row, self.acct, SPECIAL_NAME)
        self.assertFalse(ok)
        self.assertEqual(await self.page.evaluate('window.clicked'), 0)


if __name__ == "__main__":
    unittest.main()
