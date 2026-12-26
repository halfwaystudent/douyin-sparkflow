"""Offline regression tests for unlabelled IM stickers and late list mounting."""
import hashlib
import unittest
from unittest.mock import AsyncMock, patch

from core import receipt_recheck as r, im_ui
from tests import test_native_confirmation as fixture

BOTH = dict(fixture.STRONG, clientMessageFingerprint=hashlib.sha256(b'client').hexdigest())
ROW = dict(fixture.ROW, emoji=None, unlabelledSticker=True)


class StickerReadback(unittest.IsolatedAsyncioTestCase):
    async def test_immediate_confirmation_requires_both_ids(self):
        attempt = fixture.NativeConfirmation().attempt
        status, _, jobs = await attempt(BOTH, rows=(ROW,), late=True)
        self.assertEqual((status, jobs), ('sent', []))
        for receipt in (fixture.STRONG, dict(BOTH, protoOk=False), {}):
            self.assertIsNone(r.new_native_emoji([], [dict(ROW, createdMs=100)], '比心', 100, receipt=receipt))

    async def test_deferred_requires_strong_dual_id_job(self):
        _, user, (job,) = await fixture.NativeConfirmation().attempt(BOTH, rows=())
        row = dict(ROW, createdMs=job['dispatchMs']+2049)
        evidence = r.match_metadata(job, [row], account=user)
        self.assertTrue(evidence and r._evidence_matches_job(job, evidence))
        for change in (dict(receiptClientFingerprint=None), dict(receiptServerFingerprint=None),
                       dict(historyStatus='sent_unverified')):
            self.assertIsNone(r.match_metadata(dict(job, **change), [row], account=user))
        self.assertIsNone(r.match_metadata(job, [dict(row, createdMs=row['createdMs']+60000)], account=user))

    async def test_neither_path_accepts_ambiguous_stale_or_mismatched_metadata(self):
        _, user, (job,) = await fixture.NativeConfirmation().attempt(BOTH, rows=())
        at = job['dispatchMs']
        row = dict(ROW, createdMs=at)
        invalid = [[row, row], [dict(row, emoji='续火花')], [dict(row, unlabelledSticker=False)],
                   [dict(row, clientId='other')], [dict(row, serverId='other')],
                   [dict(row, clientId=None)], [dict(row, serverId=None)], [dict(row, createdMs=at-5000)]]
        for rows in invalid:
            self.assertIsNone(r.match_metadata(job, rows, account=user))
            self.assertIsNone(r.new_native_emoji([], rows, '比心', at, receipt=BOTH))
        self.assertIsNone(r.new_native_emoji([dict(row, createdMs=at-1)], [row], '比心', at, receipt=BOTH))

    async def test_waits_for_shell_and_visible_conversation_list(self):
        page = AsyncMock()
        with patch.object(im_ui, 'wait_for_saas_ui', AsyncMock(return_value=True)) as ready:
            locator = page.locator = unittest.mock.MagicMock()
            wait = locator.return_value.first.wait_for = AsyncMock()
            self.assertTrue(await r._wait_for_inbox(page))
            self.assertGreaterEqual(ready.await_args.kwargs['timeout_ms'], 50000)
            locator.assert_called_with(im_ui.SAAS_ROW_SELECTOR)
            self.assertEqual(wait.await_args.kwargs['state'], 'visible')
            self.assertGreater(r.DEFAULT_LEASE_SECONDS, r.WORKER_BUDGET_SECONDS+9)
            self.assertGreaterEqual(r.WORKER_BUDGET_SECONDS, 70)

    async def test_real_browser_sticker_structure_only(self):
        from playwright.async_api import async_playwright
        async with async_playwright() as driver:
            browser = await driver.chromium.launch()
            page = await browser.new_page()
            await page.set_content('<div id="sub-app"><div class="componentsRightPanelwrapper">'
                                   '<div data-e2e="msg-item-content"></div></div></div>')
            await page.evaluate("""() => {
              const node=document.querySelector('[data-e2e]'), root={stateNode:{}};
              root.stateNode.current=root;
              window.msg={createdAt:new Date(),isFromMe:true,clientId:'client',messageId:'123'};
              node.__reactFiber$demo=root.child={return:root,stateNode:node,memoizedProps:{message:msg}};
            }""")
            img = '<img class="MessageItemEmojiimage" width="110" height="110">'
            sticker = '<div class="MessageItemEmojiemojiBox">'+img+'</div>'
            hidden = sticker.replace('<img', '<img style="display:none"')
            await page.evaluate('html=>document.querySelector("[data-e2e]").innerHTML=html', hidden)
            self.assertEqual(await r.native_snapshot(page), [])
            await page.evaluate('()=>document.querySelector("[data-e2e]").style.minHeight="32px"')
            for html, expected in [(sticker, True), (img, False), (sticker+'text', False),
                                   (sticker+img, False), (sticker+'<video></video>', False),
                                   (sticker.replace('<img', '<img title="other"'), False),
                                   (sticker.replace('<img', '<img alt="比心"'), False),
                                   (hidden, False)]:
                await page.evaluate('html=>document.querySelector("[data-e2e]").innerHTML=html', html)
                row, = await r.native_snapshot(page)
                self.assertIs(row['unlabelledSticker'], expected)
                if expected:
                    self.assertIsNone(row['serverId'])
            await page.evaluate('html=>document.querySelector("[data-e2e]").innerHTML=html', sticker)
            for status in ('pending', 'failed', 'sending'):
                await page.evaluate('s=>msg.status=s', status)
                self.assertFalse((await r.native_snapshot(page))[0]['unlabelledSticker'])
            await page.evaluate('()=>{msg.status="sent";msg.isFromMe=false}')
            self.assertEqual(await r.native_snapshot(page), [])
            await browser.close()
