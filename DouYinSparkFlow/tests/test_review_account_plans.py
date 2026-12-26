import asyncio
from contextlib import ExitStack, nullcontext
from datetime import datetime, timedelta, timezone
from unittest import TestCase
from unittest.mock import AsyncMock, patch

from core import personal_streak as streak, tasks
from utils import config
from webui import users
from tests.test_personal_streak import ALICE, BOB
from tests import test_shared_security as fixtures

NOW = datetime(2026, 11, 2, 1, tzinfo=timezone.utc)
GLOBAL = {'messageTemplate': 'global fixture'}


class AccountPlansTests(TestCase):
    def setUp(self):
        self.fixture = fixtures.SharedConsoleTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.accounts = [*self.fixture.accounts,
                         dict(self.fixture.accounts[0], account_ref='a3', unique_id='333', username='Alice second')]
        self.accounts[0] = dict(self.accounts[0], targets=[f'Friend {n}' for n in range(12)])
        config._save_json_file(config.users_data_path(), self.accounts)
        people = users.get_web_users()
        next(p for p in people if p['username'] == 'alice')['account_refs'].append('a3')
        users.save_web_users(people)
        self.clock = patch.object(streak, '_now', return_value=NOW)
        self.clock.start()
        self.addCleanup(self.clock.stop)

    def save(self, ref='a1', **kw):
        data = dict(enabled=True, at_time='10:13', end_time='17:22', timezone_name='Asia/Shanghai',
                    messages=['account-local template'], template_mode='custom')
        data.update(kw)
        return streak.save_preferences(ALICE, account_ref=ref, **data)

    def groups(self, job, accounts=None):
        return streak.account_groups(GLOBAL, accounts or self.accounts, profile_key=job['key'],
                                     revision=job['revision'], claim=job['token'],
                                     profile_account_ref=job.get('account_ref', ''))

    def test_account_override_keeps_other_account_legacy_and_rejects_foreign_ref(self):
        legacy = self.save(None, at_time='11:00', messages=['legacy text'])
        one = self.save(expected_revision=legacy['revision'])
        self.assertEqual('11:00', streak.preferences(ALICE, 'a3')['time'])
        self.assertEqual('inherited', streak.preferences(ALICE, 'a3')['source'])
        self.assertEqual('10:13', streak.preferences(ALICE, 'a1')['time'])
        self.assertEqual('account', streak.preferences(ALICE, 'a1')['source'])
        self.assertEqual({'a1', 'a3'}, {a['account_ref'] for a in streak.account_options(ALICE)})
        self.assertEqual({'a2'}, {a['account_ref'] for a in streak.account_options(BOB)})
        with self.assertRaises(ValueError):
            self.save('a2')
        self.assertNotEqual(legacy['revision'], one['revision'])
        with self.assertRaises(streak.PreferenceConflict):
            self.save(expected_revision=legacy['revision'])
        self.assertEqual([], streak.account_groups(GLOBAL, self.accounts, manual=False))
        manual = streak.account_groups(GLOBAL, self.accounts, manual=True)
        self.assertEqual({('a1', 'account-local template'), ('a3', 'legacy text')},
                         {(a[0]['account_ref'], c['messageTemplate']) for c, a in manual})

    def test_admin_owned_global_account_is_not_blocked_by_another_owners_override(self):
        self.save('a1')
        global_account = dict(self.accounts[0], account_ref='a4', unique_id='444', username='Admin account')
        self.accounts.append(global_account)
        config._save_json_file(config.users_data_path(), self.accounts)
        effective, scoped = streak.account_groups(GLOBAL, self.accounts)[0]
        self.assertEqual('a4', scoped[0]['account_ref'])
        self.assertTrue(streak.authorized(scoped[0]))
        self.assertEqual((True, None), tasks._sender_scope_timezone(scoped[0]))
        self.assertEqual('global fixture', effective['messageTemplate'])

    def test_disabling_account_cancels_only_its_claim_and_legacy_remains_claimable(self):
        self.save(None, at_time='11:00')
        saved = self.save()
        instant = datetime.fromisoformat(saved['next_run_at'])
        job = streak.claim_due(instant)
        self.assertEqual('a1', job['account_ref'])
        with patch.object(streak, '_now', return_value=instant):
            old = self.groups(job)[0][1][0]
            self.assertTrue(streak.authorized(old))
            self.save(enabled=False)
            self.assertFalse(streak.authorized(old))
            self.assertFalse(streak.within_send_window(old))
        self.assertEqual([], self.groups(job))
        legacy = streak.claim_due(instant + timedelta(minutes=47))
        self.assertNotIn('account_ref', legacy)
        self.assertEqual(['a3'], [a['account_ref'] for _, group in self.groups(legacy) for a in group])

    def test_spread_claims_cover_independent_slots_and_match_sender(self):
        account = self.accounts[0]
        saved = self.save(send_mode='spread')
        start = NOW.replace(hour=2, minute=13)
        self.assertGreaterEqual(datetime.fromisoformat(saved['next_run_at']), start)
        times = {}
        for target in account['targets']:
            m = streak.spread_target_minute(account, target, '10:13', '17:22', start.date())
            times.setdefault(m, []).append(target)
        self.assertGreater(len(times), 1)
        seen = []
        for minute, expected in sorted(times.items()):
            due = start + timedelta(minutes=minute - (10 * 60 + 13))
            if due > start:
                early = streak.claim_due(due - timedelta(seconds=2))
                self.assertIsNone(early)
            job = streak.claim_due(due)
            current, scoped = self.groups(job)[0]
            self.assertEqual(expected, scoped[0]['targets'])
            local = due.astimezone(streak.ZoneInfo('Asia/Shanghai'))
            window = tasks._normalize_send_window(current)
            self.assertEqual(local, tasks._scheduled_send_time(account, expected[0], window, local))
            seen.extend(scoped[0]['targets'])
            streak.finish_claim(job, now=due + timedelta(seconds=3))
        self.assertCountEqual(account['targets'], seen)
        self.assertEqual('2026-11-03', streak.preferences(ALICE, 'a1')['next_run_at'][:10])

    def test_expired_spread_claim_advances_without_selecting_unknown_batch(self):
        self.accounts[0]['targets'] = ['early', 'later']
        config._save_json_file(config.users_data_path(), self.accounts)
        with patch.object(streak, 'spread_target_minute', side_effect=lambda a, target, *rest: 630 if target == 'early' else 690):
            self.save(send_mode='spread')
            first = NOW.replace(hour=2, minute=30)
            old = streak.claim_due(first)
            self.assertEqual(['early'], self.groups(old)[0][1][0]['targets'])
            later = first + timedelta(hours=1)
            self.assertIsNone(streak.claim_due(later))
            self.assertEqual('unknown', streak.preferences(ALICE, 'a1')['last_run']['status'])
            new = streak.claim_due(later)
            self.assertEqual(['later'], self.groups(new)[0][1][0]['targets'])
            self.assertEqual([], self.groups(old))

    def test_host_sending_guard_keeps_account_claim_pending(self):
        saved = self.save()
        due = datetime.fromisoformat(saved['next_run_at'])
        with patch('core.recovery_queue.allowed_now', return_value=False):
            self.assertIsNone(streak.claim_due(due))
        self.assertEqual(saved['next_run_at'], streak.preferences(ALICE, 'a1')['next_run_at'])
        with patch('core.send_pause.should_pause_sending', return_value=True):
            self.assertIsNone(streak.claim_due(due))
        self.assertEqual('a1', streak.claim_due(due + timedelta(minutes=1))['account_ref'])

    def test_expired_account_batch_is_not_reclaimed_the_same_day(self):
        saved = self.save()
        due = datetime.fromisoformat(saved['next_run_at'])
        self.assertIsNotNone(streak.claim_due(due))
        self.assertIsNone(streak.claim_due(due + timedelta(hours=1)))
        self.assertEqual('unknown', streak.preferences(ALICE, 'a1')['last_run']['status'])
        self.assertEqual('2026-11-03', streak.preferences(ALICE, 'a1')['next_run_at'][:10])

    def test_spread_slot_respects_nonexistent_and_repeated_dst_times(self):
        zone = streak.ZoneInfo('America/New_York')
        before_spring_gap = datetime(2026, 3, 8, 1, 0, tzinfo=zone)
        after_fall_back = datetime(2026, 11, 1, 1, 0, tzinfo=zone, fold=1)
        self.assertIsNone(streak._slot_at(before_spring_gap, 2 * 60 + 30))
        self.assertEqual(datetime(2026, 11, 1, 5, 30, tzinfo=timezone.utc),
                         streak._slot_at(after_fall_back, 90))

    def test_spread_aliases_share_existing_group_duplicate_guard(self):
        account = dict(self.accounts[0], targets=['群聊：测试群', '群聊:测试群', '测试群'])
        self.assertEqual(['群聊：测试群', '测试群'], streak._spread_targets(account))

    def test_busy_browser_batch_stays_due_instead_of_being_consumed(self):
        from core import send_run_telemetry
        saved = self.save()
        due = datetime.fromisoformat(saved['next_run_at'])
        job = streak.claim_due(due)
        env = {'SPARKFLOW_PERSONAL_ACCOUNT_REF':'a1', 'SPARKFLOW_PERSONAL_USER_ID':job['key'],
               'SPARKFLOW_PERSONAL_CLAIM':job['token'], 'SPARKFLOW_PERSONAL_REVISION':job['revision']}

        async def deferred(*args, **kwargs):
            send_run_telemetry.note('account_deferred')

        with (patch.dict('os.environ', env),
              patch.object(tasks, '_prepare_active_users_for_run', side_effect=lambda c, a: a),
              patch.object(tasks, '_split_sender_modes', side_effect=lambda c, a: ([], a)),
              patch.object(tasks, 'run_browser_tasks', new=AsyncMock(side_effect=deferred)),
              patch.object(tasks, 'task_run_lock', return_value=nullcontext()),
              patch.object(tasks, '_append_streak_run_report'), patch.object(tasks.notifications, 'notify_run_finished')):
            self.assertEqual('skipped_task_in_progress', asyncio.run(tasks.runTasks()))
        streak.finish_claim(job, busy=True, now=due)
        self.assertEqual((due + timedelta(minutes=1)).isoformat(), streak.preferences(ALICE, 'a1')['next_run_at'])

    @staticmethod
    def worker_context(job):
        stack = ExitStack()
        stack.enter_context(patch.dict('os.environ', {
            'SPARKFLOW_PERSONAL_ACCOUNT_REF': job['account_ref'], 'SPARKFLOW_PERSONAL_USER_ID': job['key'],
            'SPARKFLOW_PERSONAL_CLAIM': job['token'], 'SPARKFLOW_PERSONAL_REVISION': job['revision'],
        }))
        stack.enter_context(patch.object(tasks, '_append_streak_run_report'))
        stack.enter_context(patch.object(tasks.notifications, 'notify_run_finished'))
        return stack

    def test_failed_account_preflight_keeps_spread_slot_queued(self):
        self.accounts[0]['targets'] = ['first', 'later']
        config._save_json_file(config.users_data_path(), self.accounts)
        with patch.object(streak, 'spread_target_minute', side_effect=lambda a, t, *rest: 630 if t == 'first' else 690):
            saved = self.save(send_mode='spread')
            due = datetime.fromisoformat(saved['next_run_at'])
            job = streak.claim_due(due)
            with self.worker_context(job), patch.object(tasks, 'run_browser_tasks', new_callable=AsyncMock) as sender:
                # Empty cookies are real failed preflight evidence in this fixture.
                self.assertEqual('deferred_personal_pre_send', asyncio.run(tasks.runTasks()))
                sender.assert_not_awaited()
            streak.finish_claim(job, outcome='deferred_pre_send', now=due)
            plan = streak.preferences(ALICE, 'a1')
            self.assertEqual('deferred_pre_send', plan['last_run']['status'])
            self.assertIsNone(streak.claim_due(due + timedelta(minutes=2)))
            new = streak.claim_due(datetime.fromisoformat(plan['next_run_at']))
            self.assertEqual(['first'], self.groups(new)[0][1][0]['targets'])
            self.assertEqual([], self.groups(job))

    def test_partial_worker_keeps_previous_slot_closed(self):
        self.accounts[0]['targets'] = ['first', 'later']
        config._save_json_file(config.users_data_path(), self.accounts)

        async def blocked_after_dispatch(*args, **kwargs):
            tasks._note_personal_batch(attempted=True)
            tasks._note_personal_batch(blocked=True)

        with patch.object(streak, 'spread_target_minute', side_effect=lambda a, t, *rest: 630 if t == 'first' else 690):
            due = datetime.fromisoformat(self.save(send_mode='spread')['next_run_at'])
            job = streak.claim_due(due)
            with (self.worker_context(job), patch.object(tasks, '_prepare_active_users_for_run', side_effect=lambda c, a: a),
                  patch.object(tasks, '_split_sender_modes', side_effect=lambda c, a: ([], a)),
                  patch.object(tasks, 'task_run_lock', return_value=nullcontext()),
                  patch.object(tasks, 'run_browser_tasks', new=AsyncMock(side_effect=blocked_after_dispatch))):
                self.assertEqual('personal_batch_partial', asyncio.run(tasks.runTasks()))
            streak.finish_claim(job, outcome='partial', now=due)
            plan = streak.preferences(ALICE, 'a1')
            self.assertEqual('partial', plan['last_run']['status'])
            self.assertIsNone(streak.claim_due(due + timedelta(minutes=10)))
            later = streak.claim_due(datetime.fromisoformat(plan['next_run_at']))
            self.assertEqual(['later'], self.groups(later)[0][1][0]['targets'])

    def test_no_recheck_outside_account_window(self):
        saved = self.save(end_time='10:19')
        due = datetime.fromisoformat(saved['next_run_at'])
        job = streak.claim_due(due)
        streak.finish_claim(job, outcome='deferred_pre_send', now=due)
        plan = streak.preferences(ALICE, 'a1')
        self.assertEqual('window_closed_pre_send', plan['last_run']['status'])
        self.assertEqual('2026-11-03', plan['next_run_at'][:10])
        self.assertIsNone(streak.claim_due(due + timedelta(minutes=streak.PRE_SEND_RECHECK_MINUTES)))

    def test_dispatcher_does_not_confuse_proven_pre_send_pause_with_unknown(self):
        from core import personal_dispatcher as d
        job = {'account_ref': 'a1'}
        for code, outcome in ((76, 'deferred_pre_send'), (77, 'partial'), (78, 'no_dispatchable_targets'), (1, 'unknown')):
            with self.subTest(code=code), patch.object(d, 'claim_due', return_value=None), patch.object(d, 'finish_claim') as finish:
                dispatcher = d.PersonalDispatcher()
                dispatcher.job = job
                dispatcher.process = type('FixtureProcess', (), {'poll': lambda self: code})()
                dispatcher.tick()
                finish.assert_called_once_with(job, outcome=outcome)

    def test_native_emoji_presets_apply_only_to_saved_account(self):
        from core import interactive_emoji
        default_text = self.save(None, messages=['原有文字'])
        markers = list(interactive_emoji.PRESETS)
        saved = self.save(messages=markers, expected_revision=default_text['revision'])
        self.assertIs(saved.get('interactive_emoji'), True)
        alice = self.fixture.login()
        page = alice.get('/preferences/streak?account_ref=a1')
        for marker in markers:
            self.assertIn(marker, page.text)
        effective = {accounts[0]['account_ref']: c for c, accounts in streak.account_groups(GLOBAL, self.accounts, manual=True)}
        self.assertTrue(interactive_emoji.configured(effective['a1']))
        self.assertFalse(interactive_emoji.configured(effective['a3']))
        self.assertEqual(['原有文字'], streak.preferences(ALICE, 'a3')['messages'])
        self.assertNotIn('interactive_emoji', self.save(messages=['纯文字'], expected_revision=saved['revision']))

    def test_http_select_and_save_scoped_template_without_exposing_foreign_account(self):
        alice = self.fixture.login()
        page = alice.get('/preferences/streak?account_ref=a3')
        self.assertEqual(200, page.status_code)
        self.assertIn('Alice second', page.text)
        self.assertNotIn('Bob account', page.text)
        form = dict(csrf_token=self.fixture.token(alice), edit_revision='', account_ref='a3', enabled='on',
                    time='14:30', end_time='18:20', timezone='Asia/Shanghai', template_mode='global',
                    messages='ignored stale private input', send_mode='at_start')
        with patch.object(streak, 'get_config', return_value=GLOBAL):
            response = alice.post('/preferences/streak', data=form, follow_redirects=False)
            self.assertEqual(303, response.status_code)
            self.assertEqual('/preferences/streak?account_ref=a3', response.headers['location'])
            unauthorized = alice.post('/preferences/streak', data=dict(form, account_ref='a2'),
                                      headers={'X-Requested-With':'XMLHttpRequest'})
            self.assertEqual(400, unauthorized.status_code)
        self.assertEqual([], streak.preferences(ALICE, 'a3')['messages'])
        self.assertEqual('14:30', streak.preferences(ALICE, 'a3')['time'])
        self.assertEqual('unset', streak.preferences(ALICE, 'a1')['source'])
        self.assertEqual('unset', streak.preferences(BOB, 'a2')['source'])
