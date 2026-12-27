"""Offline integration tests for the unified scheduler's closing boundary."""
from contextlib import ExitStack
import os
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch
from zoneinfo import ZoneInfo

from core import personal_streak as p, tasks as t, unified_schedule as u
from tests import test_shared_security as fixtures
from utils import config as cfg

ZONE = ZoneInfo('Asia/Shanghai')
START = datetime(2026, 12, 21, 21, tzinfo=ZONE).astimezone(timezone.utc)
END = START + timedelta(minutes=1)


class WindowTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        fixture = fixtures.SharedConsoleTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.dict(os.environ, {'SPARKFLOW_UNIFIED_SCHEDULE': '1'}))
        os.environ.pop('SPARKFLOW_UNIFIED_ACTIVE_SINCE', None)
        stack.enter_context(patch.object(u.notifications, 'notify_run_finished'))
        stack.enter_context(patch.object(u.notifications, 'notify_account_window_closed'))
        self.clock = stack.enter_context(patch.object(u, 'clock', return_value=START))
        self.account = dict(fixture.accounts[0], targets=['demo'], login_generation='test',
                            cookies=[dict(name='sessionid', value='dummy')],
                            target_refs={'demo': 'sec:demo'},
                            target_uid_bindings={'demo': {'uid': '42', 'secUid': 'demo'}})
        cfg.save_config({'scheduleTimezone': 'Asia/Shanghai', 'protocolDryRun': False})
        self.plan()

    def plan(self, start='21:00', end='21:01'):
        cfg.save_userData([self.account])
        p.save_preferences({'username': 'alice', 'role': 'user'}, account_ref='a1', enabled=True,
                           at_time=start, end_time=end, timezone_name='Asia/Shanghai',
                           messages=['test'], schedule_mode='custom', send_mode='spread')

    def read(self):
        return cfg.get_userData(force_reload=True)[0]

    async def test_close_only_never_starts_an_unsent_target(self):
        self.clock.return_value = END
        with patch.object(t, 'run_browser_tasks') as send:
            await u.tick()
            self.clock.return_value += timedelta(minutes=1)
            await u.tick()
            send.assert_not_awaited()
        day = u._stored_day(self.read(), START.astimezone(ZONE).date())
        self.assertEqual(day['summary']['not_sent'], 1)

    def test_reserve_two_minutes_and_keep_short_windows_usable(self):
        for end, last in [('21:01', 0), ('21:02', 0), ('21:05', 3)]:
            minutes = {int((u.policy.slot_at(START.date(), ZONE, '21:00', end, 'a1', str(i), interval_minutes=1)
                            - START).total_seconds() // 60) for i in range(128)}
            self.assertEqual(minutes, set(range(last + 1)))

    async def test_slow_launch_and_hard_cutoff(self):
        results = []
        async def browser(settings, accounts, run_id):
            a, = accounts
            results.append(t._browser_prelaunch_targets(self.read(), ['demo'], False, scope_user=a))
            self.clock.return_value = START + timedelta(seconds=73)
            results.append(t._browser_prelaunch_targets(self.read(), ['demo'], False, scope_user=a))
            results.append(u.begin_target(a, 'demo'))
            results.append(t._mark_browser_target_in_flight(a, 'demo', run_id=run_id))
            stamp = u.clock().isoformat(timespec='seconds')
            results.append(t._persist_browser_pre_enter_unknown(a, 'demo', 'test', stamp))
            with patch.object(u.send_pause, 'should_pause_sending', return_value=True):
                results.append(await t._browser_dispatch_is_current(a, 'demo'))
            with patch.object(u, '_account_block', return_value='platform_risk'):
                results.append(await t._browser_dispatch_is_current(a, 'demo'))
            old = self.read()
            cfg.save_userData([dict(old, login_generation='changed')])
            results.append(await t._browser_dispatch_is_current(a, 'demo'))
            cfg.save_userData([old])
            self.clock.return_value = END + timedelta(seconds=119)
            results.append(await t._browser_dispatch_is_current(a, 'demo'))
            self.clock.return_value += timedelta(seconds=1)
            results.append(await t._browser_dispatch_is_current(a, 'demo'))
        with patch.object(t, 'run_browser_tasks', browser):
            await u.tick()
        self.assertEqual(results, [['demo'], [], True, True, True, False, False, False, True, False])

    async def test_queued_targets_do_not_inherit_grace(self):
        self.account['targets'].append('other')
        self.plan()
        results = []
        async def browser(settings, accounts, run_id):
            a, = accounts
            targets = t._browser_prelaunch_targets(self.read(), a['targets'], False, scope_user=a)
            results.append(len(targets))
            results.append(u.begin_target(a, targets[0]))
            self.clock.return_value = END
            results.append(u.permitted(a, targets[0]))
            results.append(u.begin_target(a, targets[1]))
            results.append(u.permitted(a, targets[1]))
        with patch.object(t, 'run_browser_tasks', browser):
            await u.tick()
        self.assertEqual(results, [2, True, True, False, False])

    async def test_delay_before_browser_launch_does_not_qualify(self):
        results = []
        async def browser(settings, accounts, run_id):
            a, = accounts
            self.clock.return_value = END
            results.append(t._browser_prelaunch_targets(self.read(), a['targets'], False, scope_user=a))
            results.append(u.permitted(a, 'demo'))
        with patch.object(t, 'run_browser_tasks', browser):
            await u.tick()
        self.assertEqual(results, [[], False])

    async def test_midnight_grace_counts_once_and_prevents_next_day_repeat(self):
        self.plan('23:59', '24:00')
        opened = START.replace(hour=15, minute=59)
        self.clock.return_value = opened
        sent = []
        async def browser(settings, accounts, run_id):
            a, = accounts
            if not t._browser_prelaunch_targets(self.read(), ['demo'], False, scope_user=a):
                return
            self.clock.return_value += timedelta(seconds=73)
            if not t._mark_browser_target_in_flight(a, 'demo', run_id=run_id):
                return
            stamp = u.clock().isoformat(timespec='seconds')
            if not t._persist_browser_pre_enter_unknown(a, 'demo', 'test', stamp):
                return
            if await t._browser_dispatch_is_current(a, 'demo'):
                sent.append(stamp)
                t._persist_browser_send_success(a, 'demo', 'test', stamp, server_receipt={
                    'call': 'message_send', 'httpStatus': 200, 'ok': True, 'protoOk': True},
                    dom_bubble_seen=True)
        with patch.object(t, 'run_browser_tasks', browser):
            await u.tick()
            self.assertEqual(len(sent), 1)
            await u.tick()
            self.clock.return_value = opened + timedelta(days=1)
            await u.tick()
            self.assertEqual(len(sent), 1)
        self.assertEqual(u._stored_day(self.read(), opened.astimezone(ZONE).date())['summary']['accepted'], 1)

    async def test_closed_window_does_not_retry_unknown_outcome(self):
        calls = []
        async def browser(settings, accounts, run_id):
            a, = accounts
            calls.append(run_id)
            t._browser_prelaunch_targets(self.read(), ['demo'], False, scope_user=a)
            if t._mark_browser_target_in_flight(a, 'demo', run_id=run_id):
                t._persist_browser_pre_enter_unknown(a, 'demo', 'test', START.isoformat(timespec='seconds'))
        with patch.object(t, 'run_browser_tasks', browser):
            for seconds in (0, 15, 60, 75, 181, 1199):
                self.clock.return_value = START + timedelta(seconds=seconds)
                await u.tick()
        self.assertEqual(len(calls), 1)
        self.assertEqual(u._stored_day(self.read(), START.date())['summary']['unknown'], 1)

    def test_schedule_copy(self):
        from jinja2 import Environment
        from pathlib import Path
        for name in ('dashboard', 'login', 'personal_streak'):
            html = Path('webui/templates', name+'.html').read_text(encoding='utf-8')
            Environment().parse(html)
            if name == 'personal_streak':
                self.assertIn('name="end_time"', html)
                self.assertNotIn('一轮有限的补发', html)
            if name == 'login':
                self.assertNotIn('结束后自动兜底补发', html)

    async def test_browser_budget_capped_at_grace_end(self):
        import asyncio
        from unittest.mock import AsyncMock
        budgets = []
        async def stage(stage, operation, *, timeout_seconds, **kw):
            operation.close()
            budgets.append(timeout_seconds)
        async def browser(settings, accounts, run_id):
            a, = accounts
            with patch.object(t, '_acquire_browser_account_lock', AsyncMock(return_value=(1, 2, 3))), \
                    patch.object(t, '_release_browser_account_lock'), patch.object(t, '_run_browser_stage', stage):
                await t.do_user_task(None, a, asyncio.Semaphore(1), {}, {'enabled': False}, {},
                                     'direct', run_id=run_id)
        with patch.object(t, 'run_browser_tasks', browser):
            await u.tick()
        self.assertEqual(len(budgets), 1)
        self.assertLessEqual(budgets[0], 180)
        self.assertGreater(budgets[0], 179)
