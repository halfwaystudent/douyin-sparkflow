"""Single dispatch coordinator, backed by the account ledger and the existing send lock."""
import asyncio
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
import logging
import os
import uuid
from zoneinfo import ZoneInfo

from core import notifications, personal_streak, send_pause, streak_state, unified_ledger as policy
from core.identity import account_login_generation, account_uid
from utils.config import get_config, get_userData, update_user_data

TICKET = '_unified_ticket'
STATE = 'unified_schedule_state'
logger = logging.getLogger('app')
UTC = timezone.utc


def enabled():
    return personal_streak.unified_schedule_enabled()


def clock():
    return datetime.now(UTC)


def _tasks():
    from core import tasks
    return tasks


def _live(user):
    return streak_state.find_matching_account(get_userData(force_reload=True), user)


def _digest(config, user, window):
    data = (config, user['_personal_scope'], window)
    return sha256(json.dumps(data, sort_keys=True, default=str).encode()).hexdigest()


def _ticket(user):
    return user.get(TICKET) if enabled() else None


def target_key(account, name):
    tasks = _tasks()
    if tasks.parse_chat_target(name)[0] == 'group':
        target_id = tasks.get_bound_group_conversation_id(account, name)
        if target_id:
            return f'group:{target_id}'
    return streak_state.resolve_target_ref(account, name)


def _mapping(account):
    result = {}
    for name in personal_streak._spread_targets(account):
        key = target_key(account, name)
        if key:
            result.setdefault(key, name)
    return result


def _storage(account):
    return account.get(STATE) or {}


def _stored_day(account, day):
    return (_storage(account).get('days') or {}).get(day.isoformat(), {})


def _record_day(account, day):
    root = account.setdefault(STATE, {})
    days = root.setdefault('days', {})
    # A single per-account file is bounded; previous-day entries are retained.
    cutoff = (day - timedelta(days=7)).isoformat()
    for key in list(days):
        if key < cutoff:
            days.pop(key)
    return days.setdefault(day.isoformat(), {})


def _foreign_midnight_outcome(account, key, day, zone):
    # Old-window sends that occurred after midnight consume today's
    # physical-day dispatch as well. Keep yesterday's summary attribution.
    for old_key, entry in (_storage(account).get('days') or {}).items():
        if old_key >= day.isoformat():
            continue
        result = (entry.get('targets') or {}).get(key) or {}
        try:
            if datetime.fromisoformat(result['at']).astimezone(zone).date() == day:
                return result['outcome']
        except (KeyError, TypeError, ValueError):
            continue
    return None


def _outcome(account, key, name, day, zone):
    own = (_stored_day(account, day).get('targets') or {}).get(key) or {}
    known = own.get('outcome')
    if known and known != 'unknown':
        return known
    foreign = _foreign_midnight_outcome(account, key, day, zone)
    if foreign:
        return foreign
    boundary = policy.window_opening(day, zone, '00:00')
    state = streak_state.target_state(account, name, boundary)
    status = state.get('status')
    event = streak_state.state_event_at(state)
    state_today = event is not None and event.astimezone(zone).date() == day
    history = streak_state.history_entry(account, name, zone)
    written = _tasks()._parse_sent_at(history.get('sentAt'), zone)
    history_today = written is not None and written.astimezone(zone).date() == day
    if ((state_today and status in streak_state.CONFIRMED_STATES) or
            (history_today and history.get('status') in {'confirmed', 'sent_receipt_only'})):
        return 'accepted'
    if own.get('outcome') == 'unknown' or (state_today and status == streak_state.STATE_SENT_UNVERIFIED) or history_today:
        return 'unknown'
    result = streak_state.failure_entry(account, name, zone)
    attempted = _tasks()._parse_sent_at(result.get('lastAttemptAt'), zone)
    if attempted and attempted.astimezone(zone).date() == day:
        if result.get('category') == 'send_rejected':
            return 'rejected'
        if result.get('category') not in _RETRYABLE_TARGET_BEFORE_DISPATCH:
            return 'not_sent'
    return None


_RETRYABLE_TARGET_BEFORE_DISPATCH = {'browser_stage_timeout', 'browser_page_unavailable', 'network_unavailable',
                                      'friend_list_unavailable', 'navigation_timeout', 'chat_input_timeout', 'timeout'}


def _account_block(account, day, now):
    if streak_state.platform_risk_active(account, now) or streak_state.refusal_8101_active(account, now):
        return 'platform_risk'
    if account.get('browser_cleanup_blocked') or (account.get('account_failure') or {}).get('category') in {
            'browser_cleanup_blocked', 'browser_dialog_blocked'}:
        return 'review'
    return policy.account_block(_storage(account).get('fault'), day=day, now=now,
                                generation=account_login_generation(account))


def _context(user, now):
    ticket = _ticket(user)
    if not ticket:
        return None
    fresh = _live(user)
    if (fresh is None or account_login_generation(fresh) != account_login_generation(user)
            or account_uid(fresh) != account_uid(user)):
        return None
    config = get_config(force_reload=True)
    if config.get('protocolDryRun'):
        return None
    row = next(personal_streak.unified_accounts(config, [fresh]), None)
    if row is None:
        return None
    settings, scoped, window = row
    if ticket['digest'] != _digest(settings, scoped, window):
        return None
    health = streak_state.preflight_account(fresh, now)
    if not health['healthy'] and policy.classify_account_fault(health.get('category')) != 'transient':
        return None
    day = ticket['day']
    zone = ZoneInfo(window[2])
    opening, deadline = _boundaries(day, window)
    row = _stored_day(fresh, day)
    if row.get('closed') or _account_block(fresh, day, now):
        return None
    if (ticket.get('final') or ticket.get('deadline') != deadline or now < opening
            or now >= deadline + policy.IN_FLIGHT_GRACE):
        return None
    return fresh, zone


def _time_allowed(ticket, target, now):
    deadline = ticket['deadline']
    if now < deadline:
        return True
    return (now < deadline + policy.IN_FLIGHT_GRACE
            and ticket.get('active_target') == target)


def admit_launch(user, targets):
    """The account lock is held. A new browser may only start in the window."""
    ticket = _ticket(user)
    if not ticket or clock() >= ticket['deadline']:
        return []
    # With one target the browser launch is already work for that target.
    # Multi-target scans may select in a different order than their inputs.
    if len(targets) == 1:
        ticket['active_target'] = targets[0]
    return targets


def begin_target(user, target):
    """Never transfer the grace period to another member of the batch."""
    ticket = _ticket(user)
    if not ticket or target not in ticket['targets'] or not _time_allowed(ticket, target, clock()):
        return False
    ticket['active_target'] = target
    return True


def permitted(user, target, *, dispatch=False, now=None):
    """Run immediately before staging and again immediately before the click."""
    sample_after_reads = now is None
    now = now or clock()
    context = _context(user, now)
    if sample_after_reads:
        now = clock()
    if (context is None or not _time_allowed(user[TICKET], target, now)
            or send_pause.should_pause_sending(now=now)):
        return False
    fresh, zone = context
    ticket = user[TICKET]
    key = ticket['targets'].get(target)
    if not key or _mapping(fresh).get(key) != target:
        return False
    if dispatch:
        reserved = (_stored_day(fresh, ticket['day']).get('targets') or {}).get(key) or {}
        return (reserved.get('run_id') == ticket['run_id'] and reserved.get('outcome') == 'unknown'
                and now < ticket['dispatch_until'])
    if _outcome(fresh, key, target, ticket['day'], zone):
        return False
    # Do not open another in-flight lease, including held by a manual run.
    return not streak_state.attempt_in_progress(fresh, target, now)


def record_barrier(account, source, target, now):
    """Use the very same encrypted transaction as pre-Enter outcome-unknown."""
    ticket = _ticket(source)
    if not ticket:
        return True
    key = ticket['targets'].get(target)
    if (not key or _mapping(account).get(key) != target or now >= ticket['dispatch_until']
            or account_login_generation(account) != account_login_generation(source)):
        return False
    day = _record_day(account, ticket['day'])
    if day.get('closed') or not _time_allowed(ticket, target, now):
        return False
    if _outcome(account, key, target, ticket['day'], ZoneInfo(ticket['zone'])):
        return False
    day.setdefault('targets', {})[key] = {'outcome': 'unknown', 'at': now.isoformat(), 'run_id': ticket['run_id']}
    return True


def record_pre_dispatch_failure(account, source, target, category):
    """Keep a target-local failure on its original schedule day."""
    ticket = _ticket(source)
    if not ticket or policy.classify_account_fault(category) or account_login_generation(account) != account_login_generation(source):
        return
    key = ticket['targets'].get(target)
    if key:
        entries = _record_day(account, ticket['day']).setdefault('targets', {})
        entries.setdefault(key, {'outcome': 'not_sent', 'run_id': ticket['run_id']})


def record_outcome(account, source, target, outcome):
    ticket = _ticket(source)
    if not ticket or account_login_generation(account) != account_login_generation(source):
        return
    key = ticket['targets'].get(target)
    day = _record_day(account, ticket['day'])
    entries = day.setdefault('targets', {})
    before = entries.get(key) or {}
    if before.get('run_id') == ticket['run_id'] and before.get('outcome') == 'unknown':
        entries[key] = dict(before, outcome=outcome)


def record_account_fault(account, source, now, category):
    ticket = _ticket(source)
    if not ticket or account_login_generation(account) != account_login_generation(source):
        return
    root = account.setdefault(STATE, {})
    root['fault'] = policy.account_fault(root.get('fault'), day=ticket['day'], now=now,
                                        category=category, generation=account_login_generation(account))


def record_account_healthy(account, source):
    ticket = _ticket(source)
    if not ticket or account_login_generation(account) != account_login_generation(source):
        return
    root = account.setdefault(STATE, {})
    root['fault'] = policy.account_healthy(root.get('fault'), day=ticket['day'], generation=account_login_generation(account))


def _boundaries(day, window):
    start, end, tz = window
    return policy.window_opening(day, tz, start), policy.window_deadline(day, tz, end)


def _close(config, account, window, day, now):
    zone = ZoneInfo(window[2])

    def save(rows):
        fresh = streak_state.find_matching_account(rows, account)
        if fresh is None:
            return None, False
        row = _record_day(fresh, day)
        if row.get('closed'):
            return dict(row.get('summary') or {}), False
        totals = dict(accepted=0, rejected=0, unknown=0, not_sent=0)
        for key, name in _mapping(fresh).items():
            totals[_outcome(fresh, key, name, day, zone) or 'not_sent'] += 1
        row.update(closed=True, summary=totals, closed_at=now.isoformat(), notify_pending=True)
        return totals, True

    totals = update_user_data(save, force_reload=True)
    if totals is None:
        return
    notifications.notify_account_window_closed(config, account, schedule_tz=zone, day=day, now=now, outcomes=totals)

    def confirm(rows):
        fresh = streak_state.find_matching_account(rows, account)
        if fresh is None:
            return None, False
        entry = _stored_day(fresh, day)
        return None, bool(entry.pop('notify_pending', None))
    update_user_data(confirm, force_reload=True)


def _cleanup_claims(account, ticket):
    # The worker has exited the browser stage. An in-flight claim for this
    # run with no pre-submit barrier was never eligible for actual dispatch.
    def save(rows):
        fresh = streak_state.find_matching_account(rows, account)
        if fresh is None:
            return None, False
        states = fresh.get('target_states') or {}
        changed = False
        for name in ticket['targets']:
            key = streak_state.resolve_target_ref(fresh, name)
            row = states.get(key) or {}
            if row.get('status') == streak_state.STATE_IN_FLIGHT and row.get('runId') == ticket['run_id']:
                row['leaseExpiresAt'] = '1970-01-01T00:00:00+00:00'
                changed = True
        return None, changed
    update_user_data(save, force_reload=True)


def _reserve_batch(account, day, batch):
    """Called under task_run_lock. Persist before launching a browser."""
    def save(rows):
        fresh = streak_state.find_matching_account(rows, account)
        if fresh is None or account_login_generation(fresh) != account_login_generation(account):
            return False, False
        row = _record_day(fresh, day)
        if row.get('closed') or row.get('last_batch', '') >= batch.isoformat():
            return False, False
        row['last_batch'] = batch.isoformat()
        return True, True
    return bool(update_user_data(save, force_reload=True))


def next_check(now):
    """Find the earliest next batch or closing boundary across account zones."""
    config = get_config(force_reload=True)
    minutes = policy.interval_minutes(config)
    step = timedelta(minutes=minutes)
    wake = now + timedelta(days=1)
    for _, _, window in personal_streak.unified_accounts(config, get_userData(force_reload=True)):
        day = now.astimezone(ZoneInfo(window[2])).date()
        opening, deadline = _boundaries(day, window)
        if now >= deadline:
            opening, deadline = _boundaries(day + timedelta(days=1), window)
        if now < opening:
            wake = min(wake, opening)
        else:
            following = opening + ((now - opening) // step + 1) * step
            wake = min(wake, following if following <= policy.last_batch(opening, deadline, step) else deadline)
    return wake


def _candidates(config, now, *, round_at=None, since=None):
    minutes = policy.interval_minutes(config)
    step = timedelta(minutes=minutes)
    options = []
    cutoff = os.getenv('SPARKFLOW_UNIFIED_ACTIVE_SINCE')
    active_since = datetime.fromisoformat(cutoff) if cutoff else None
    for settings, account, window in personal_streak.unified_accounts(config, get_userData(force_reload=True)):
        zone = ZoneInfo(window[2]); today = now.astimezone(zone).date()
        targets = _mapping(account)
        if not targets:
            continue
        for day in (today - timedelta(days=1), today):
            opening, deadline = _boundaries(day, window)
            if opening >= deadline or now < opening or (active_since and deadline <= active_since):
                continue
            record = _stored_day(account, day)
            if record.get('closed'):
                if record.get('notify_pending'):
                    options.append((0, deadline, settings, account, window, day, {}, None))
                    break
                continue
            if now >= deadline:
                # No catch-up dispatch. Only summarize a previous day with a
                # ledger entry or a window that has just crossed midnight.
                if day != today and not record and now >= deadline + policy.IN_FLIGHT_GRACE:
                    continue
                options.append((0, deadline, settings, account, window, day, {}, None))
                break
            # A delayed serial worker drains only the round it started with.
            sample = round_at or now
            if sample < opening:
                continue
            batch = opening + ((sample - opening) // step) * step
            if (batch > policy.last_batch(opening, deadline, step)
                    or record.get('last_batch', '') >= batch.isoformat()
                    or (since is not None and batch <= since)):
                continue
            due = []
            for key, name in targets.items():
                if _outcome(account, key, name, day, zone) or streak_state.attempt_in_progress(account, name, now):
                    continue
                slot = policy.slot_at(day, zone, *window[:2], account['account_ref'], key,
                                      interval_minutes=minutes)
                if slot <= batch:
                    due.append((slot, name, key))
            blocked = _account_block(account, day, now) or send_pause.should_pause_sending(now=now)
            if due and not blocked:
                due.sort()
                options.append((1, due[0][0], settings, account, window, day,
                                {name: key for _, name, key in due}, batch))
    return sorted(options, key=lambda row: (row[0], row[1], row[3]['account_ref']))


async def tick(now=None, *, round_at=None, since=None):
    """Process one account under the shared lock. Drain serially in run()."""
    if not enabled():
        return False
    probe = now or clock()
    # Optional rollout fence: do not backfill or notify for windows whose
    # original deadline predates activation. Does not constrain daily hours.
    activation = os.getenv('SPARKFLOW_UNIFIED_ACTIVE_SINCE')
    if activation and probe < datetime.fromisoformat(activation):
        return False
    config = get_config(force_reload=True)
    if config.get('protocolDryRun') or not _candidates(config, probe, round_at=round_at, since=since):
        return False
    t = _tasks()
    try:
        with t.task_run_lock():
            now = now or clock()
            config = get_config(force_reload=True)
            if config.get('protocolDryRun'):
                return False
            options = _candidates(config, now, round_at=round_at, since=since)
            if not options:
                return False
            _, _, settings, account, window, day, targets, batch = options[0]
            if batch is None:
                _close(config, account, window, day, now)
                return True
            if not _reserve_batch(account, day, batch):
                return False
            run_id = uuid.uuid4().hex
            _, deadline = _boundaries(day, window)
            ticket = {'run_id': run_id, 'day': day, 'zone': window[2], 'targets': targets,
                      'deadline': deadline, 'dispatch_until': deadline + policy.IN_FLIGHT_GRACE,
                      'digest': _digest(settings, account, window)}
            scoped = dict(account, targets=list(targets), **{TICKET: ticket})
            # Presence of a preflight network snapshot alone is not a live
            # network test. Let the browser recheck routes after cooldown.
            health = streak_state.preflight_account(account, now)
            failure = health.get('category')
            previous_id = t._ACTIVE_RUN_ID
            t._ACTIVE_RUN_ID = run_id
            status = 'completed'
            try:
                if not health['healthy'] and policy.classify_account_fault(failure) != 'transient':
                    t._persist_account_send_failure(scoped, failure, health.get('reason') or failure, now.isoformat(), list(targets))
                else:
                    with streak_state.using_schedule_timezone(ZoneInfo(window[2])):
                        await t.run_browser_tasks(settings, [scoped], run_id=run_id)
            except Exception:
                status = 'failed'
                logger.exception('Unified send run failed')
            finally:
                t._ACTIVE_RUN_ID = previous_id
                _cleanup_claims(account, ticket)
                fresh = _live(account)
                if fresh is not None:
                    zone = ZoneInfo(window[2])
                    with streak_state.using_schedule_timezone(zone):
                        notifications.notify_run_finished(run_id, status, config, [fresh], schedule_tz=zone,
                                                          send_window={}, legacy_summary=False, now=clock())
            try:
                from core import flame_sync
                flame_sync.schedule_background_sync(account_refs=[account.get('account_ref')], delay_seconds=8)
            except Exception:
                logger.warning('Post-send flame sync scheduling failed', exc_info=True)
            # A failed account must not starve another account in this round.
            return True
    except t.TaskRunAlreadyInProgress:
        return False


def _schedule_revision():
    from utils.config import config_path
    from webui.users import USERS_FILE
    return tuple(path.stat().st_mtime_ns if path.exists() else None
                 for path in (config_path(), USERS_FILE))


def _write_status(sample, wake):
    from pathlib import Path
    path = Path('logs/unified-scheduler.status')
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f'{sample.isoformat()} {wake.isoformat()}\n', encoding='ascii')


async def run():
    # File timestamps detect edited plans without repeatedly scanning targets.
    # Keep one fixed cutoff while draining, then coalesce any missed rounds.
    since = None
    while True:
        try:
            revision = _schedule_revision()
            sample = clock()
            if since is None:
                since = sample.replace(second=0, microsecond=0) - timedelta(microseconds=1)
            wake = next_check(sample)
            while await tick(round_at=sample, since=since):
                await asyncio.sleep(0)
            since = sample
            while revision == _schedule_revision():
                _write_status(sample, wake)
                delay = (wake - clock()).total_seconds()
                if delay <= 0:
                    break
                await asyncio.sleep(min(30, delay))
        except Exception as exc:
            logger.error('Unified schedule check failed: %s', type(exc).__name__)
            await asyncio.sleep(30)


if __name__ == '__main__':
    asyncio.run(run())
