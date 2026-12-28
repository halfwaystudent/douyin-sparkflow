"""Synthetic accounts only. No browser, notifications or network."""
import asyncio
import unittest
from datetime import datetime, timedelta
from unittest.mock import patch
from core import unified_schedule as u, personal_streak as p, tasks as t
from tests import test_window_grace as windows
from utils import config as cfg
from webui import ops

START, ZONE = windows.START, windows.ZONE


class BatchTests(unittest.IsolatedAsyncioTestCase):
    setUp = windows.WindowTests.setUp
    plan = windows.WindowTests.plan
    read = windows.WindowTests.read

    def test_grid_is_relative_to_open_and_avoids_last_minute(self):
        def times(end, interval):
            return {u.policy.slot_at(START.date(), ZONE, '10:07', end, 'a', str(i),
                                     interval_minutes=interval).astimezone(ZONE).strftime('%H:%M')
                    for i in range(160)}
        self.assertEqual(times('11:08', 20), {'10:07','10:27','10:47'})
        self.assertEqual(times('10:08', 20), {'10:07'})
        self.assertEqual(times('10:39', 10), {'10:07','10:17','10:27','10:37'})
        slots = {u.policy.slot_at(START.date(), ZONE, '10:00', '20:00', 'a', str(i),
                                  interval_minutes=20).astimezone(ZONE).strftime('%H:%M')
                 for i in range(800)}
        self.assertEqual((len(slots), min(slots), max(slots)), (30, '10:00', '19:40'))

    async def test_each_due_account_once_even_without_progress(self):
        self.account.update(targets=['demo','other'])
        self.plan('21:00','21:41')
        second = dict(self.account, account_ref='a2', unique_id='222', username='second')
        cfg.save_userData([self.account, second])
        p.save_preferences({'username':'bob','role':'user'},account_ref='a2',enabled=True,
                           at_time='21:00',end_time='21:41',timezone_name='Asia/Shanghai',
                           messages=['test'],schedule_mode='custom',send_mode='spread')
        calls = []
        async def browser(settings, accounts, run_id):
            a, = accounts
            calls.append((a['account_ref'], sorted(a['targets'])))
            await asyncio.sleep(0)
        with patch.object(t, 'run_browser_tasks', browser), patch.object(u.policy, 'slot_at',return_value=START):
            with t.task_run_lock():
                await u.tick()
                self.assertFalse(calls)
            await asyncio.gather(u.tick(), u.tick())
            await u.tick()
            self.clock.return_value += timedelta(minutes=19,seconds=59)
            await u.tick()
            self.assertEqual(calls, [('a1',['demo','other']), ('a2',['demo','other'])])
            self.clock.return_value += timedelta(seconds=1)
            await u.tick()
            self.assertEqual(len(calls), 3)

    def test_preview_and_worker_share_configured_interval(self):
        self.plan('21:00', '22:00')
        c=cfg.get_config(force_reload=True)
        c['dailySendWindow']['scheduleIntervalMinutes']=12
        cfg.save_config(c)
        snapshot_now = datetime.now(ops._schedule_timezone()).replace(
            hour=20, minute=0, second=0, microsecond=0,
        )
        self.assertIn(
            snapshot_now.strftime('%m-%d'),
            ops.get_schedule_snapshot(now=snapshot_now)['nextTriggerDisplay'],
        )
        self.assertEqual('10:00-20:00/20m', ops.preview_daily_schedule('10:00-20:00/12m')['label'])
        self.assertEqual(u.next_check(START+timedelta(seconds=10)),START+timedelta(minutes=12))
        self.assertEqual(u.next_check(START-timedelta(seconds=10)),START)
        for i in range(10):
            target='friend'+str(i)
            row=dict(self.account,targets=[target])
            cfg.save_userData([row])
            key=u.target_key(row,target)
            due=u.policy.slot_at(START.date(),ZONE,'21:00','22:00','a1',key,interval_minutes=12)
            self.assertEqual(u._candidates(c,START+timedelta(minutes=59))[0][1],due)
            status=ops._build_target_status(row,target,START.astimezone(ZONE),
                {'unified_window': ('21:00','22:00','Asia/Shanghai'), 'scheduleIntervalMinutes':12})
            self.assertEqual(status['scheduledAt'],due.isoformat(timespec='seconds'))

    async def test_process_restart_and_no_late_catchup(self):
        self.plan('21:00','21:41')
        with patch.object(t, 'run_browser_tasks') as send, patch.object(u.policy,'slot_at',return_value=START):
            await u.tick()
            self.clock.return_value += timedelta(seconds=13)
            await u.tick()
            send.assert_awaited_once()
            self.clock.return_value = START+timedelta(minutes=40)
            await u.tick()
            self.assertEqual(send.await_count, 1)
            self.clock.return_value += timedelta(minutes=1)
            await u.tick()
            self.assertEqual(send.await_count, 1)

    def test_unaligned_close_and_startup_budget(self):
        self.plan('21:07','21:48')
        self.assertEqual(u.next_check(START),START+timedelta(minutes=7))
        self.assertEqual(u.next_check(START+timedelta(minutes=7)),START+timedelta(minutes=27))
        self.assertEqual(u.next_check(START+timedelta(minutes=27)),START+timedelta(minutes=48))

    async def test_real_loop_wakes_on_boundary_not_every_fifteen_seconds(self):
        self.plan('21:00','22:00')
        self.clock.return_value = START - timedelta(seconds=13)
        checked = []
        async def sample(**kwargs):
            checked.append(self.clock.return_value)
            if len(checked) == 4:
                raise asyncio.CancelledError
            return False
        async def advance(seconds):
            self.clock.return_value += timedelta(seconds=seconds)
        with patch.object(u, 'tick', sample), patch.object(u.asyncio, 'sleep', advance):
            with self.assertRaises(asyncio.CancelledError):
                await u.run()
        self.assertEqual(checked[1:], [START+timedelta(minutes=i) for i in (0,20,40)])

    async def test_busy_browser_does_not_hold_serial_queue(self):
        waits=[]
        async def busy(*a, **kw):
            waits.append(kw.get('wait_seconds'))
            raise RuntimeError('timed out waiting for browser account lock for test')
        async def browser(settings, accounts, run_id):
            with patch.object(t, '_acquire_browser_account_lock', busy):
                await t.do_user_task(None, accounts[0], asyncio.Semaphore(1), {}, {'enabled':False}, {},
                                     'direct',run_id=run_id)
        with patch.object(t, 'run_browser_tasks', browser):
            await u.tick()
        self.assertEqual(waits,[0])

    async def test_new_round_while_serial_queue_drains(self):
        self.plan('21:00','22:00')
        with patch.object(t,'run_browser_tasks') as send, patch.object(u.policy,'slot_at',return_value=START):
            await u.tick(round_at=START)
            self.clock.return_value=START+timedelta(minutes=21)
            await u.tick(round_at=START)
            self.assertEqual(send.await_count,1)
            await u.tick(round_at=self.clock.return_value,since=START)
            self.assertEqual(send.await_count,2)
