"""Offline native sticker confirmation, including the real sender and history CAS."""
import hashlib
import tempfile
import time
import unittest
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch

from core import interactive_emoji, receipt_recheck as recheck, tasks
from core.msg_builder import using_message_config
from tests.test_browser_stage_timeouts import flow
from tests.test_receipt_recheck import write_users, read_users
from webui import ops


MESSAGE = '[互动表情:比心]'
OPTIONS = {'interactiveEmojiTemplates': True, 'literalMessageTemplates': True,
           'sendStrategy': {'messageVariants': [MESSAGE]}}
RECEIPT = {'call': 'message_send', 'httpStatus': 200, 'ok': True, 'protoOk': True}
STRONG = dict(RECEIPT, serverMessageFingerprint=hashlib.sha256(b'123').hexdigest())
ROW = dict(clientId='client', serverId='123', emoji='比心')


class NativeConfirmation(unittest.IsolatedAsyncioTestCase):
    async def attempt(self, receipt, *, rows=(ROW,), late=False, old='', new='', ambiguous=False,
                      identity=True):
        with flow() as (user, page, context, browser, chat, release, run), ExitStack() as st:
            user.update(targets=['first'], account_ref='acct', login_generation='gen',
                        target_uid_bindings={'first': {'uid': 'peer', 'secUid': 'sec-peer'}},
                        target_refs={'first': 'sec:sec-peer'})
            click = AsyncMock(return_value=True)
            def snapshot(*args):
                if not click.await_count or (late and snap.await_count == 2):
                    return []
                return [dict(row, createdMs=time.time_ns() // 1_000_000) for row in rows]
            snap = AsyncMock(side_effect=snapshot)
            summary = {'enabled': True, 'send_response_seen': bool(receipt),
                       'send_request_seen': bool(receipt), 'send_receipt': receipt,
                       'ambiguous_send': ambiguous}
            for obj, key, value in [
                (tasks, 'locate_chat_input', AsyncMock(return_value=(chat, tasks._SAAS_CHAT_INPUT_SELECTOR))),
                (tasks, 'build_message', lambda **kw: MESSAGE),
                (tasks, '_mark_browser_target_in_flight', lambda *a, **kw: True),
                (tasks, 'start_im_send_observer', AsyncMock(return_value=AsyncMock(return_value=summary))),
                (tasks.saas_editor, 'read_state', AsyncMock(return_value='empty')),
                (interactive_emoji, 'open_picker', AsyncMock(return_value=True)),
                (interactive_emoji, 'dismiss_picker', AsyncMock()),
                (tasks.friend_chat_guard, 'click_interactive_emoji', click),
                (tasks.friend_chat_guard, 'verify_friend', AsyncMock(return_value=(identity, 'changed'))),
                (recheck, 'native_snapshot', snap),
                (tasks, '_detect_send_failure_indicator', AsyncMock(side_effect=lambda *a: new if click.await_count else old)),
            ]:
                st.enter_context(patch.object(obj, key, value))
            st.enter_context(using_message_config(OPTIONS))
            await run()
            self.assertEqual(click.await_count, 1)
            chat.press.assert_not_awaited()
            now = datetime.now(timezone.utc)
            status = ops._build_target_status(user, 'first', now, {'enabled': False})['status']
            return status, user, list(user.get(recheck.QUEUE_KEY, {}).values())

    async def test_matching_receipt_and_late_bubble_confirm_once(self):
        status, _, jobs = await self.attempt(STRONG, late=True)
        self.assertEqual((status, jobs), ('sent', []))

    async def test_plain_emoji_remains_a_text_send(self):
        with flow() as (user, page, context, browser, chat, release, run), using_message_config(OPTIONS):
            user['targets'] = ['first']
            tasks.build_message.return_value = '😊'
            tasks.start_im_send_observer.return_value.return_value = {
                'enabled': True, 'send_request_seen': True, 'send_response_seen': True,
                'send_receipt': RECEIPT}
            await run()
            chat.press.assert_awaited_once_with('Enter')
            now = datetime.now(timezone.utc)
            self.assertEqual(ops._build_target_status(user, 'first', now, {'enabled': False})['status'], 'sent')
            self.assertFalse(user.get(recheck.QUEUE_KEY))

    async def test_idless_receipt_and_no_observation_do_not_match_arbitrary_history(self):
        status, _, jobs = await self.attempt(RECEIPT, rows=())
        self.assertEqual((status, jobs), ('sent_receipt_only', []))

    async def test_busy_sender_does_not_consume_a_readback(self):
        from scripts import receipt_recheck_job
        with patch.object(recheck, 'task_run_active', return_value=True), \
                patch.object(recheck, 'claim_due_job', return_value=None) as claim:
            await receipt_recheck_job.main()
            claim.assert_not_called()

    async def test_missing_receipt_and_late_bubble_are_queued(self):
        status, _, jobs = await self.attempt({}, late=True)
        self.assertEqual((status, len(jobs)), ('unconfirmed', 1))

    async def test_previous_warning_does_not_mask_new_evidence(self):
        status, _, jobs = await self.attempt({}, old='retry', new='retry')
        self.assertEqual((status, len(jobs)), ('unconfirmed', 1))

    async def test_new_warning_ambiguous_or_no_bubble_stays_manual(self):
        for kw in [dict(new='retry'), dict(ambiguous=True), dict(rows=()), dict(rows=(ROW, ROW)),
                   dict(identity=False)]:
            status, _, jobs = await self.attempt({}, **kw)
            with self.subTest(case=kw):
                self.assertEqual((status, jobs), ('unconfirmed', []))

    async def test_refusal_blocks_even_with_matching_bubble(self):
        rejected = dict(RECEIPT, ok=False, rejection={'key': 'status_code', 'value': 8610})
        status, user, jobs = await self.attempt(rejected)
        self.assertEqual((status, jobs), ('failed', []))
        self.assertEqual(tasks.manual_send_bucket(user, 'first', datetime.now(timezone.utc)), 'blocked')

    async def test_never_promote_conflicting_ids_wrong_label_or_changed_conversation(self):
        for kw in [dict(rows=(dict(ROW, serverId='999'),)), dict(rows=(dict(ROW, emoji='续火花'),)),
                   dict(rows=(ROW, ROW)), dict(identity=False), dict(new='retry')]:
            status, _, _ = await self.attempt(STRONG, **kw)
            self.assertEqual(status, 'sent_receipt_only')
        conflict = dict(STRONG, clientMessageFingerprint=hashlib.sha256(b'unrelated').hexdigest())
        status, _, _ = await self.attempt(conflict)
        self.assertEqual(status, 'sent_receipt_only')

    async def test_deferred_receipt_requires_prescribed_label_and_id(self):
        status, user, jobs = await self.attempt(STRONG, rows=())
        self.assertEqual((status, len(jobs)), ('sent_receipt_only', 1))
        self.verify_history(user, jobs[0])

    async def test_receipt_without_id_uses_observed_sticker_only_for_readback(self):
        status, user, jobs = await self.attempt(RECEIPT)
        self.assertEqual((status, len(jobs)), ('sent_receipt_only', 1))
        self.verify_history(user, jobs[0])

    def verify_history(self, user, job):
        self.assertNotIn('比心', str(job))
        observed = dict(ROW, createdMs=job['dispatchMs'])
        for wrong in [dict(observed, emoji='续火花'), dict(observed, serverId='999'),
                      dict(observed, emoji=None), dict(observed, createdMs=job['dispatchMs']-30000)]:
            self.assertIsNone(recheck.match_metadata(job, [wrong], account=user))
        evidence = recheck.match_metadata(job, [observed], account=user)
        self.assertTrue(evidence)
        due = datetime.fromisoformat(job['dueAt']) + timedelta(seconds=1)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'test.json'
            write_users(path, [user])
            claim = recheck.claim_due_job(path=path, now=due)
            self.assertTrue(recheck.confirm_job_cas(claim, evidence, now=due))
            account, = read_users(path)
            self.assertEqual(ops._build_target_status(account, 'first', due, {'enabled': False})['status'], 'sent')
            self.assertFalse(recheck.confirm_job_cas(claim, evidence, now=due))

    async def test_browser_ignores_layout_whitespace_only(self):
        from playwright.async_api import async_playwright
        async with async_playwright() as driver:
            browser = await driver.chromium.launch()
            page = await browser.new_page()
            await page.set_content('<div id="sub-app"><div class="componentsRightPanelwrapper">'
                                   '<div data-e2e="msg-item-content"></div></div></div>')
            await page.evaluate("""() => {
              const node=document.querySelector('[data-e2e]'), root={stateNode:{}};
              root.stateNode.current=root;
              const message={createdAt:new Date(),isFromMe:true,clientId:'client',serverId:'123'};
              node.__reactFiber$demo=root.child={return:root,stateNode:node,memoizedProps:{message}};
            }""")
            img = '<img alt="比心" width="32" height="32">'
            for html, expected in [(' \n<span>'+img+'</span> ', '比心'), ('abc'+img, None),
                                   (img+'word', None), (img+img, None), (img+'<img width=12 height=12>', None)]:
                await page.evaluate('html=>document.querySelector("[data-e2e]").innerHTML=html', html)
                self.assertEqual((await recheck.native_snapshot(page))[0]['emoji'], expected)
            await browser.close()
