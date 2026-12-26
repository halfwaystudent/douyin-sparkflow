"""Offline regression tests for list-only identity scans and manual recovery."""
import unittest
from unittest.mock import patch

from playwright.async_api import async_playwright

from core import friend_identity, friends, identity, saas_group_guard, session_check
from tests.test_review_emoji_guards import HTML, COMMIT, BOUND_ID, TARGET


class FriendRowTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        runtime = await async_playwright().start()
        self.addAsyncCleanup(runtime.stop)
        browser = await runtime.chromium.launch()
        self.addAsyncCleanup(browser.close)
        self.page = await browser.new_page(offline=True)
        await self.page.set_content(HTML.replace("群聊", "全部"))
        await self.page.evaluate(COMMIT, {"type": 1, "shortId": BOUND_ID})
        self.row = self.page.locator('[data-e2e="conversation-item"]')
        await self.row.evaluate("""row => {
            const container = document.createElement('div');
            container.className = 'conversationConversationListwrapper';
            row.before(container);
            container.append(row);
            window.presses = 0;
            row.onmousedown = row.onclick = () => window.presses++;
        }""")

    async def test_complete_read_without_profile_responses(self):
        await self.row.evaluate("""row => {
          row.__reactFiber$fixture.memoizedProps.conversation = {
            type:1, id:'0:1:101:202', toParticipantUserId:'202',
            firstPageParticipant:{participants:[
              {user_id:'101',sec_uid:'self'}, {user_id:'202',sec_uid:'other'}]}
          };
        }""")
        with patch.object(friends, "SAAS_FRIEND_QUIET_SECONDS", 0):
            result = await friends._collect_saas_friend_names(self.page)
        self.assertTrue(result.complete)
        account = {"targets": [TARGET, "群聊：test"]}
        result.finish_identities(friend_identity.UserDetailCollector(purpose="refresh"), account)
        self.assertEqual([{"nickname": TARGET, "uid":"202", "secUid":"other"}], result.uid_entries)
        status = friend_identity.reconcile_targets(account, result.uid_entries, scan_complete=True, scanned_names=result)
        self.assertEqual(0, status["bindings"]["pending"])
        self.assertEqual(1, status["bindings"]["total"])
        self.assertEqual("202", friend_identity.target_binding(account, TARGET)["uid"])
        self.assertEqual(0, await self.page.evaluate("window.presses"))

    async def test_group_recycled_and_disagreeing_rows(self):
        read = saas_group_guard.read_row_metadata
        self.assertEqual("demo-sec", (await read(self.row))["secUid"])
        await self.row.evaluate("row => row.__reactFiber$fixture.memoizedProps.conversation.type = 2")
        self.assertNotIn("uid", await read(self.row))
        await self.row.evaluate("""row => {
          const c = row.__reactFiber$fixture.memoizedProps.conversation;
          c.type = 1;
          c.toParticipantUserId = '504';
        }""")
        self.assertNotIn("uid", await read(self.row))
        await self.row.evaluate("row => row.__reactFiber$fixture.return.child = null")
        self.assertIsNone(await read(self.row))


class BindingTests(unittest.TestCase):
    def test_duplicates_and_missing_sec_uid(self):
        account = {"targets": ["A", "B", "群聊：test"]}
        entries = [dict(nickname="A", uid=str(x), secUid="s"+str(x)) for x in (100, 200)]
        entries.append(dict(nickname="B", uid="300", secUid=""))
        friend_identity.reconcile_targets(account, entries, scanned_names=["A","B"], scan_complete=True)
        self.assertEqual(2, friend_identity.binding_summary(account)["pending"])
        self.assertFalse(friend_identity.target_binding(account, "A"))
        self.assertIn("同名", friend_identity.binding_summary(account)["text"])

    def test_conflict_alias_and_disabled(self):
        peer = dict(nickname="A", uid="101", secUid="secretA")
        alias = dict(peer, uid="secretA")
        self.assertEqual([alias], friend_identity.combine_scan_entries([alias], [peer], {}))
        with self.assertRaises(ValueError):
            friend_identity.combine_scan_entries([peer], [dict(peer, secUid="other")], {})
        collector = friend_identity.UserDetailCollector(purpose="refresh")
        collector.disabled = True
        scan = friends.FriendScanResult(["A"], complete=True, uid_entries=[peer])
        scan.finish_identities(collector, {})
        self.assertFalse(scan.uid_entries)

    def test_dialog_requires_verified_manual_confirmation_and_no_risk(self):
        checked = "2026-12-11T00:02:00+00:00"
        row = dict(platform_uid="12345678", identity_binding={"source":identity.IDENTITY_SOURCE},
                   login_generation="g1", account_failure={"category":"browser_dialog_blocked",
                                                         "lastAttemptAt":"2026-12-11T00:01:00+00:00"},
                   patrol=dict(checkedAt=checked, login=dict(identity="verified",ok=True),
                               completed=True, conclusion="ok", trigger="manual"))
        session_check.record_check(row, "manual", at=checked)
        clear = session_check.acknowledge_dialog
        self.assertFalse(clear(dict(row, login_generation="g2"), checked))
        self.assertFalse(clear(dict(row, account_failure={"category":"identity_verification_required"}), checked))
        self.assertFalse(clear(row, "stale"))
        with patch.object(session_check.streak_state, "platform_risk_active", return_value=True):
            self.assertFalse(clear(row, checked))
        self.assertTrue(clear(row, checked))
        self.assertFalse(clear(row, checked))
        self.assertTrue(session_check.current_sender(row, row))
