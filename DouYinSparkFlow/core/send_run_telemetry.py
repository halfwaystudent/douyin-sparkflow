"""Bounded, privacy-minimized observability for send runs and account faults."""
import json
from collections import Counter
from contextvars import ContextVar

_run_counts = ContextVar('send_run_counts', default=None)
_EVIDENCE = frozenset({'platform_accepted', 'explicit_rejection', 'no_strong_receipt', 'account_failure', 'account_deferred', 'account_skipped'})


def begin_run():
    counts = Counter()
    return counts, _run_counts.set(counts)


def end_run(token):
    _run_counts.reset(token)


def note(evidence):
    counts = _run_counts.get()
    if counts is not None and evidence in _EVIDENCE:
        counts[evidence] += 1

def observed(evidence):
    counts = _run_counts.get()
    return counts.get(evidence, 0) if counts is not None else 0


_MODES = frozenset({'manual_single', 'manual', 'manual_failed_only', 'manual_unsent_only', 'scheduled', 'scheduled_recovery', 'reconcile'})
_EVENTS = frozenset({'task_finished', 'account_failure', 'account_deferred', 'account_skipped'})
_CATEGORIES = frozenset({'browser_capacity', 'browser_stage_timeout', 'browser_resource_unavailable', 'browser_cleanup_blocked', 'friend_list_unavailable', 'friend_identity_mismatch', 'friend_identity_unavailable', 'group_identity_unavailable', 'login_required', 'navigation_timeout', 'network_unavailable', 'browser_page_unavailable', 'browser_dialog_blocked', 'sending_paused', 'personal_authorization_changed', 'dispatch_ineligible', 'account_cooldown'})
_STAGES = frozenset({'browser_launch', 'whole_account', 'open_chat_page', 'friend_list', 'scan_next_target', 'login_check', 'navigation', 'seed_cookies', 'page_readiness', 'dispatch_enter', 'read_observer', 'confirm_message', 'cleanup'})
_STATUSES = frozenset({'completed', 'reconciled', 'failed', 'cancelled', 'skipped_sending_paused', 'skipped_recovery_disabled', 'skipped_recovery_protection', 'skipped_recovery_requires_browser', 'skipped_no_runnable_accounts', 'skipped_no_enabled_accounts', 'skipped_task_in_progress', 'deferred_personal_pre_send', 'personal_batch_partial'})
_CAPACITY_REASONS = frozenset({'startup_busy', 'capacity_busy', 'profile_busy', 'capacity_cleanup_unproven', 'profile_cleanup_unproven', 'capacity_state_io_error', 'invalid_capacity', 'unsupported_lock_platform', 'capacity_directory_must_be_absolute'})


def emit(logger, event, *, mode, category='', stage='', status='', target_count=None, counts=None, capacity_reason=''):
    """Record enums and counts, never names, exception text, cookies or payloads."""
    if event not in _EVENTS:
        return
    try:
        if event in {'account_failure', 'account_deferred', 'account_skipped'}:
            note(event)
        record = {'event': event, 'mode': mode if mode in _MODES else 'other'}
        if counts is not None:
            record['browser_evidence'] = {k: counts[k] for k in sorted(_EVIDENCE) if counts.get(k)}
        if category:
            record['category'] = category if category in _CATEGORIES else 'other'
        if category == 'browser_capacity' and capacity_reason:
            record['capacity_reason'] = capacity_reason if capacity_reason in _CAPACITY_REASONS else 'other'
        if stage:
            record['stage'] = stage if stage in _STAGES else 'other'
        if status:
            record['status'] = status if status in _STATUSES else 'other'
        if type(target_count) is int and target_count >= 0:
            record['target_count'] = target_count
        logger.info('Send task telemetry v1 %s', json.dumps(record, separators=(',', ':'), sort_keys=True))
    except Exception:
        # Observability failure must not change task behavior.
        pass


def account_mode(user, allow_retry=False, run_mode='scheduled'):
    if allow_retry:
        return 'manual_single'
    if user.get('_automatic_recovery'):
        return 'scheduled_recovery'
    return run_mode


def browser_failure_stage(reason):
    """Extract a known stage marker from our own timeout exception only."""
    marker = 'browser_stage_timeout stage='
    if isinstance(reason, str) and reason.startswith(marker):
        stage = reason[len(marker):].split(' ', 1)[0]
        return stage if stage in _STAGES else 'other'
    return ''
