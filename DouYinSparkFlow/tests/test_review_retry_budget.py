"""Local refusal retry budgets: durable reservations, cutoff, and compatibility."""
import json
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest

from core import automatic_recovery as A, recovery_queue as Q, tasks, streak_state
from tests import test_automatic_recovery as recovery_fixtures
from tests.test_automatic_recovery import CFG, recovery_store
from tests.test_refusal_8101_fallback import refused_8101
from tests.test_refusal_retry import refused_8610


TARGET = 'friend'
SHANGHAI = ZoneInfo('Asia/Shanghai')


def local(hour, minute=0, day=6):
    return datetime(2026, 11, day, hour, minute, tzinfo=SHANGHAI)


def config(**policy):
    return dict(deepcopy(CFG), automaticRecovery={'enabled': True, **policy})


def read_account(path):
    return json.loads(path.read_text(encoding='utf-8'))[0]


def ticketed(account, now, run_id):
    scoped = deepcopy(account)
    scoped[A.TICKET] = {'day': now.date().isoformat(), 'target': TARGET, 'runId': run_id}
    return scoped


def record_refusal(user, now, receipt_fixture=refused_8101, **kwargs):
    receipt = receipt_fixture()['failure_queue'][TARGET]['serverReceipt']
    tasks._persist_browser_send_failure(user, TARGET, 'synthetic text', 'send_rejected',
        'synthetic refusal', now.astimezone(timezone.utc).isoformat(timespec='seconds'),
        server_receipt=receipt, **kwargs)


@pytest.fixture(autouse=True)
def queue_timezone(monkeypatch):
    monkeypatch.setenv('SPARKFLOW_TIMEZONE', 'Asia/Shanghai')
    token = streak_state.MANUAL_RISK_RETRY.set(True)
    yield
    streak_state.MANUAL_RISK_RETRY.reset(token)


def test_three_retries_across_durable_claims_for_8101():
    user, start = recovery_fixtures.RecoveryCallerTests.fresh(), local(14)
    with recovery_store([user], start) as (path, clock), \
            patch.object(Q, 'get_config', return_value=config(refusalMaxAttempts=3)), \
            patch.object(Q.random, 'randint', side_effect=[45, 90, 45, 90]) as delay, \
            patch.object(tasks, '_scheduled_send_time', return_value=start-timedelta(minutes=1)):
        now = start
        for number in range(4):
            clock.now.return_value = now
            run_id = f'run-{number}'
            scoped = ticketed(read_account(path), now, run_id)
            assert A.claim(scoped, TARGET, run_id)
            # The initial (unsent) claim is excluded; final allowed retry can still Enter.
            claimed = Q.target_entry(read_account(path), TARGET, now)
            assert (claimed['sequence'], claimed['automaticRetryAttempts']) == (number + 1, number)
            assert A.dispatch_allowed(scoped, now)
            assert not A.claim(scoped, TARGET, run_id)
            assert tasks._persist_browser_pre_enter_unknown(scoped, TARGET, 'synthetic', now.isoformat())
            rejected_at = now + timedelta(seconds=1)
            record_refusal(scoped, rejected_at, refused_8101,
                           override_sent_unverified=True)
            saved = read_account(path)
            waiting = Q.target_entry(saved, TARGET, rejected_at)
            assert waiting['automaticRetryAttempts'] == number
            wait = [45, 90][number % 2]
            now = rejected_at + timedelta(minutes=wait)
            assert waiting['nextAttemptAt'] == now.astimezone(timezone.utc).isoformat()
            assert not Q.due(saved, TARGET, now - timedelta(seconds=1))
            assert Q.due(read_account(path), TARGET, now) is (number < 3)
        assert [call.args for call in delay.call_args_list] == [(45, 90)] * 4
        clock.now.return_value = now
        before = path.read_bytes()
        latest = read_account(path)
        assert Q.get_automatic_retry_block_reason(Q.target_entry(latest, TARGET, now), now) == 'automatic_retry_budget_exhausted'
        assert A.project_due(latest, CFG['dailySendWindow'], now) == ([], [], [], [TARGET])
        assert not A.claim(ticketed(latest, now, 'blocked'), TARGET, 'blocked')
        assert path.read_bytes() == before


def test_8610_stops_one_account_instead_of_reserving_a_retry():
    user, now = recovery_fixtures.RecoveryCallerTests.fresh(), local(14)
    with recovery_store([user], now) as (path, _clock), patch.object(Q, 'get_config', return_value=config()):
        record_refusal(user, now, refused_8610)
        saved = read_account(path)
        assert not Q.target_entry(saved, TARGET, now)
        assert not A.permitted(saved, TARGET, now + timedelta(hours=3))
        assert tasks.streak_state.platform_risk_active(saved, local(23, 59))
        assert not tasks.streak_state.platform_risk_active(saved, local(0, day=7))
        assert not tasks.streak_state.platform_risk_active(recovery_fixtures.RecoveryCallerTests.fresh(), now)
        assert tasks.manual_send_bucket(saved, TARGET, now) == "blocked"


def test_deadline_uses_local_clock_and_never_shortens_cooldown():
    user, source = recovery_fixtures.RecoveryCallerTests.fresh(), local(20, 30)
    policy = config(refusalDeadlineLocal='22:00')
    with patch.object(Q, 'get_config', return_value=policy), \
            patch.object(Q.random, 'randint', return_value=90):
        cutoff = local(22).astimezone(timezone.utc)
        row = Q.schedule_target(user, TARGET, source, source, 'refusal')
        assert row['nextAttemptAt'] == local(22).isoformat()
        assert Q.get_automatic_retry_block_reason(row, source, config=policy) == 'automatic_retry_deadline_exceeded'
        assert not Q.due(user, TARGET, cutoff)
        assert Q.reserve(user, TARGET, cutoff, 'cutoff') is None
        assert Q.reserve(user, TARGET, cutoff, 'cutoff-as-first', first=True) is None


def test_claim_rechecks_time_after_lock_wait_without_persisting():
    user, now, cutoff = recovery_fixtures.RecoveryCallerTests.fresh(), local(21, 59), local(22)
    with recovery_store([user], now) as (path, _clock), \
            patch.object(Q, 'get_config', return_value=config(refusalDeadlineLocal='22:00')), \
            patch.object(Q.random, 'randint', return_value=45):
        record_refusal(user, local(20))
        latest = read_account(path)
        assert A.permitted(latest, TARGET, now)
        before = path.read_bytes()
        with patch.object(A, 'clock', side_effect=[now, cutoff]):
            assert not A.claim(ticketed(latest, now, 'waited'), TARGET, 'waited')
        assert path.read_bytes() == before
        assert Q.get_automatic_retry_block_reason(Q.target_entry(latest, TARGET, cutoff), cutoff) == 'automatic_retry_deadline_exceeded'


def test_reserved_retry_may_enter_before_deadline_but_not_at_deadline():
    user, now, cutoff = recovery_fixtures.RecoveryCallerTests.fresh(), local(21, 59), local(22)
    with recovery_store([user], now) as (path, _clock), \
            patch.object(Q, 'get_config', return_value=config(refusalMaxAttempts=1, refusalDeadlineLocal='22:00')), \
            patch.object(Q.random, 'randint', return_value=45):
        record_refusal(user, local(20))
        scoped = ticketed(read_account(path), now, 'last')
        assert A.claim(scoped, TARGET, 'last')
        assert A.dispatch_allowed(scoped, now)
        assert not A.dispatch_allowed(scoped, cutoff)
        with patch.object(A, 'clock', side_effect=[now, cutoff]):
            assert not A.dispatch_allowed(scoped)
        assert A.dispatch_allowed(user, cutoff)  # No auto ticket: unchanged manual path.


def test_claim_rechecks_cap_from_fresh_settings_inside_transaction():
    user, now = recovery_fixtures.RecoveryCallerTests.fresh(), local(18)
    policy = config(refusalMaxAttempts=3)
    with recovery_store([user], now) as (path, _clock), \
            patch.object(Q, 'get_config', return_value=policy), \
            patch.object(Q.random, 'randint', return_value=45):
        record_refusal(user, local(16))
        latest = read_account(path)
        assert A.permitted(latest, TARGET, now)
        before = path.read_bytes()
        do_claim = tasks.update_user_data.side_effect

        def change_policy(mutator, **kwargs):
            policy['automaticRecovery']['refusalMaxAttempts'] = 0
            return do_claim(mutator, **kwargs)

        with patch.object(tasks, 'update_user_data', side_effect=change_policy):
            assert not A.claim(ticketed(latest, now, 'stale-plan'), TARGET, 'stale-plan')
        assert path.read_bytes() == before


def test_queue_reservation_rechecks_after_permission_and_rolls_back_inflight():
    user, now = recovery_fixtures.RecoveryCallerTests.fresh(), local(18)
    policy = config(refusalMaxAttempts=3)
    with recovery_store([user], now) as (path, _clock), \
            patch.object(Q, 'get_config', return_value=policy), \
            patch.object(Q.random, 'randint', return_value=45):
        record_refusal(user, local(16))
        scoped = ticketed(read_account(path), now, 'became-blocked')
        before = path.read_bytes()
        original_reserve = Q.reserve

        def block_during_reserve(*args, **kwargs):
            policy['automaticRecovery']['refusalMaxAttempts'] = 0
            return original_reserve(*args, **kwargs)

        with patch.object(Q, 'reserve', side_effect=block_during_reserve) as reserve:
            assert not A.claim(scoped, TARGET, 'became-blocked')
            reserve.assert_called_once()
        assert path.read_bytes() == before


def test_manual_override_claim_bypasses_configured_automatic_bounds(monkeypatch):
    user, now = recovery_fixtures.RecoveryCallerTests.fresh(), local(22)
    with recovery_store([user], now) as (path, _clock), \
            patch.object(Q, 'get_config', return_value=config(refusalMaxAttempts=0, refusalDeadlineLocal='21:00')), \
            patch.object(Q.random, 'randint', return_value=45), \
            monkeypatch.context() as manual:
        manual.delenv('SPARKFLOW_RECOVERY_PASS')
        manual.setenv('SPARKFLOW_MANUAL_RUN', '1')
        record_refusal(user, local(20))
        latest = read_account(path)
        assert not A.permitted(latest, TARGET, now)
        assert tasks._mark_browser_target_in_flight(latest, TARGET, run_id='manual', allow_retry=True)
        row = Q.target_entry(read_account(path), TARGET, now)
        assert row['automaticRetryAttempts'] == 0


@pytest.mark.parametrize('policy', [
    {'refusalMaxAttempts': True}, {'refusalMaxAttempts': -1}, {'refusalMaxAttempts': '3'},
    {'refusalMaxAttempts': 1.5}, {'refusalDeadlineLocal': 2200},
    {'refusalDeadlineLocal': '24:00'}, {'refusalDeadlineLocal': '1:00'},
    {'refusalDeadlineLocal': '21:60'}, {'refusalDeadlineLocal': ''},
])
def test_malformed_settings_fail_closed_for_refusal_only(policy):
    user, now = recovery_fixtures.RecoveryCallerTests.fresh(), local(18)
    with patch.object(Q, 'get_config', return_value=config(**policy)), \
            patch.object(Q.random, 'randint', return_value=45):
        row = Q.schedule_target(user, TARGET, now, local(16), 'refusal')
        assert Q.get_automatic_retry_block_reason(row, now) == 'automatic_retry_policy_invalid'
        assert not Q.due(user, TARGET, now)
        assert Q.reserve(user, TARGET, now, 'no-refusal') is None
        row = Q.schedule_target(user, 'other', now, now, 'unsent')
        assert Q.get_automatic_retry_block_reason(row, now) is None
        assert Q.due(user, 'other', now)
        assert Q.reserve(user, 'other', now, 'unsent')


def test_legacy_sequence_is_not_retry_count_and_fossil_claim_keeps_budget():
    user, now = recovery_fixtures.RecoveryCallerTests.fresh(), local(18)
    with patch.object(Q, 'get_config', return_value=config(refusalMaxAttempts=1)), \
            patch.object(Q.random, 'randint', return_value=45):
        Q.schedule_target(user, TARGET, now, local(16), 'refusal')
        legacy = next(iter(user[Q.KEY].values()))
        legacy.pop('automaticRetryAttempts')
        legacy['sequence'] = 7  # Historical sequence did not distinguish refused vs unsent.
        assert Q.due(user, TARGET, now)
        assert Q.reserve(user, TARGET, now, 'fossil')['sequence'] == 8
        restarted = json.loads(json.dumps(user))
        row = Q.target_entry(restarted, TARGET, now)
        assert row['state'] == 'waiting'  # The reservation has no owning run.
        assert row['automaticRetryAttempts'] == 1
        assert Q.get_automatic_retry_block_reason(row, now) == 'automatic_retry_budget_exhausted'
        assert Q.reserve(restarted, TARGET, now, 'after-crash') is None
        tomorrow = now + timedelta(days=1)
        fresh = Q.schedule_target(restarted, TARGET, tomorrow, tomorrow - timedelta(hours=2), 'refusal')
        assert fresh['automaticRetryAttempts'] == 0
        assert Q.due(restarted, TARGET, tomorrow)


@pytest.mark.parametrize('count', [True, -1, '0', 1])
def test_malformed_persisted_retry_count_never_opens_budget(count):
    user, now = recovery_fixtures.RecoveryCallerTests.fresh(), local(18)
    with patch.object(Q, 'get_config', return_value=config(refusalMaxAttempts=3)), \
            patch.object(Q.random, 'randint', return_value=45):
        Q.schedule_target(user, TARGET, now, local(16), 'refusal')
        next(iter(user[Q.KEY].values()))['automaticRetryAttempts'] = count
        assert Q.target_entry(user, TARGET, now) is None
        assert not Q.due(user, TARGET, now)
        assert Q.reserve(user, TARGET, now, 'malformed-ledger') is None


def test_null_configuration_keeps_legacy_unbounded_retries():
    user, start = recovery_fixtures.RecoveryCallerTests.fresh(), local(11)
    with patch.object(Q, 'get_config', return_value=config(refusalMaxAttempts=None, refusalDeadlineLocal=None)), \
            patch.object(Q.random, 'randint', return_value=45):
        for number in range(6):
            source = start + timedelta(hours=number)
            Q.schedule_target(user, TARGET, source, source, 'refusal')
            now = source + timedelta(minutes=45)
            assert Q.due(user, TARGET, now)
            assert Q.reserve(user, TARGET, now, f'run-{number}')
