"""Fail-closed in-account metadata for automatic recovery (no I/O)."""
from __future__ import annotations

import os
import random
import re
from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from core import streak_state
from utils.config import get_config

CONFIG_KEY = "automaticRecovery"
KEY = "automatic_recovery_queue"
ACCOUNT_KEY = "automatic_recovery_account"
_RETRY_ATTEMPTS = "automaticRetryAttempts"
_BUDGET_EXHAUSTED = "automatic_retry_budget_exhausted"
_DEADLINE_EXCEEDED = "automatic_retry_deadline_exceeded"
_INVALID_POLICY = "automatic_retry_policy_invalid"
_LOCAL_CUTOFF = re.compile(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]")
_ACCOUNT_CATEGORIES = {"browser_stage_timeout", "friend_list_unavailable", "network_unavailable", "browser_page_unavailable"}


def enabled(config=None):
    config = get_config(force_reload=True) if config is None else config
    return isinstance(config, dict) and isinstance(config.get(CONFIG_KEY), dict) and config[CONFIG_KEY].get("enabled") is True


def _aware(value):
    return isinstance(value, datetime) and value.tzinfo is not None and value.utcoffset() is not None


def _parse(value):
    if isinstance(value, datetime):
        return value if _aware(value) else None
    if not isinstance(value, str) or not value:
        return None
    try:
        value = value[:-1] + "+00:00" if value.endswith("Z") else value
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if _aware(parsed) else None


def _tz():
    name = (os.getenv("SPARKFLOW_TIMEZONE") or os.getenv("TZ") or "Asia/Shanghai").strip()
    try:
        return ZoneInfo(name), name
    except Exception:
        return None, name


def _ctx(now):
    zone, name = _tz()
    if not _aware(now) or zone is None:
        return None
    local = now.astimezone(zone)
    return zone, name, local, local.date().isoformat()


def allowed_now(now, day=None, config=None):
    context = _ctx(now)
    if context is None:
        return False
    if not enabled(config):
        return True
    _, _, local, today = context
    if day is not None and str(day) != today:
        return False
    return (local.hour, local.minute) >= (10, 0) and (local.hour, local.minute) < (23, 50)


def _risk_pause_blocks_queue(account, now):
    """Keep platform-risk (8610) rows out of the queue."""
    return streak_state.platform_risk_active(account, now)


def _retry_attempts(row):
    # Legacy sequence mixed initial/unsent claims with refusal retries; it
    # cannot prove how many of either occurred. Count from the first new claim.
    count = row.get(_RETRY_ATTEMPTS, 0)
    sequence = row.get("sequence")
    if type(count) is not int or type(sequence) is not int or not 0 <= count <= sequence:
        return None
    return count


def _automatic_retry_block_reason(row, now, config, *, reserved=False):
    policy = config[CONFIG_KEY]
    cap = policy.get("refusalMaxAttempts")
    raw_cutoff = policy.get("refusalDeadlineLocal")
    attempts = _retry_attempts(row)
    if (attempts is None or (cap is not None and (type(cap) is not int or cap < 0))
            or (raw_cutoff is not None and (not isinstance(raw_cutoff, str)
                                            or not _LOCAL_CUTOFF.fullmatch(raw_cutoff)))):
        return _INVALID_POLICY
    # The final allowed claim increments attempts to exactly the cap; its own
    # Enter may proceed. An operator lowering the cap may still revoke it.
    if cap is not None and (cap == 0 or attempts > cap or (attempts == cap and not reserved)):
        return _BUDGET_EXHAUSTED
    if raw_cutoff is not None:
        context = _ctx(now)
        due_at = _parse(row.get("nextAttemptAt"))
        if context is None or due_at is None or row.get("day") != context[3]:
            return _INVALID_POLICY
        zone, _, local, _ = context
        cutoff = datetime.combine(local.date(), time.fromisoformat(raw_cutoff), tzinfo=zone)
        cutoff_utc = cutoff.astimezone(timezone.utc)
        # Use an instant (first occurrence on a repeated clock hour): a clock
        # rollback cannot reopen the window, or shorten a randomized cooldown.
        if now.astimezone(timezone.utc) >= cutoff_utc or due_at.astimezone(timezone.utc) >= cutoff_utc:
            return _DEADLINE_EXCEEDED
    return None


def get_automatic_retry_block_reason(record, now=None, *, config=None):
    """Return a stable reason for a waiting refusal row, or None.

    Optional automaticRecovery settings: refusalMaxAttempts (non-negative int)
    and refusalDeadlineLocal (exclusive HH:MM in the recovery queue's timezone).
    Absent/null settings preserve legacy behavior. Use a current target_entry.
    """
    if not isinstance(record, dict) or record.get("kind") != "refusal" or record.get("state") != "waiting":
        return None
    config = get_config(force_reload=True) if config is None else config
    if not enabled(config):
        return None
    return _automatic_retry_block_reason(record, datetime.now(timezone.utc) if now is None else now, config)


def _generation(account):
    value = account.get("login_generation", "") if isinstance(account, dict) else ""
    return value if isinstance(value, str) else None


def _ids(account, target):
    if not isinstance(account, dict) or not isinstance(target, str) or not target.strip():
        return None
    binding = streak_state.target_uid_binding(account, target)
    canonical = streak_state.resolve_target_ref(account, target)
    if not isinstance(canonical, str) or not canonical:
        return None
    refs = [canonical]
    uid = str(binding.get("uid") or "").strip() if binding else ""
    sec = str(binding.get("secUid") or binding.get("sec_uid") or "").strip() if binding else ""
    if uid:
        refs.append("peer:" + uid)
    if sec:
        refs.append("sec:" + sec)
    return canonical, list(dict.fromkeys(refs)), [ref for ref in refs if ref.startswith(("peer:", "sec:"))]


def _valid_base(row, context, generation, now):
    if not isinstance(row, dict) or not isinstance(generation, str):
        return None
    zone, name, _, today = context
    if row.get("timezone") != name or not isinstance(row.get("day"), str) or not isinstance(row.get("generation"), str):
        return None
    source = _parse(row.get("sourceAt"))
    next_at = _parse(row.get("nextAttemptAt"))
    refs = row.get("identityRefs")
    seq = row.get("sequence")
    if (source is None or next_at is None or next_at < source or source > now or
            source.astimezone(zone).date().isoformat() != row["day"] or
            not isinstance(refs, list) or not refs or any(not isinstance(x, str) or not x for x in refs) or
            len(set(refs)) != len(refs) or _retry_attempts(row) is None or
            row.get("kind") not in {"refusal", "unsent"} or
            row.get("state") not in {"waiting", "claimed", "done"}):
        return None
    if row["state"] == "claimed":
        claimed = _parse(row.get("claimedAt"))
        if (claimed is None or claimed > now or claimed < next_at or seq < 1
                or not isinstance(row.get("runId"), str) or not row["runId"]):
            return None
    if row["state"] == "done":
        done = _parse(row.get("doneAt"))
        if done is None or done > now:
            return None
    return source, next_at, refs, today


def _find(account, target, now):
    context = _ctx(now)
    # Capture a prior alias before resolve_target_ref may replace it.  A name
    # whose persisted stable identity changed is a conflict, not a new target.
    prior = ""
    refs_map = account.get("target_refs") if isinstance(account, dict) else None
    if isinstance(refs_map, dict):
        wanted = streak_state.normalize_target_name(target).casefold()
        for name, ref in refs_map.items():
            if streak_state.normalize_target_name(name).casefold() == wanted:
                prior = str(ref or "")
                break
    ident = _ids(account, target)
    generation = _generation(account)
    if context is None or ident is None or generation is None:
        return "bad", None, None, context, ident, generation
    bucket = account.get(KEY)
    if bucket is None:
        return "missing", None, None, context, ident, generation
    if not isinstance(bucket, dict):
        return "bad", None, None, context, ident, generation
    canonical, refs, stable = ident
    hits = []
    for key, row in bucket.items():
        row_refs = row.get("identityRefs") if isinstance(row, dict) else []
        if str(key) in refs or (isinstance(row_refs, list) and set(row_refs).intersection(refs)):
            hits.append((key, row))
    if not hits:
        # The same visible name used to resolve to a queued stable identity.
        # Do not let a rebinding silently turn that into an apparent absence.
        if prior and any(
            isinstance(row, dict) and prior in (row.get("identityRefs") or [])
            for row in bucket.values()
        ):
            return "bad", None, None, context, ident, generation
        return "missing", None, None, context, ident, generation
    if len(hits) != 1:
        return "bad", None, None, context, ident, generation
    key, row = hits[0]
    valid = _valid_base(row, context, generation, now)
    if valid is None:
        return "bad", key, row, context, ident, generation
    source, _, old_refs, today = valid
    if row["day"] != today:
        return "stale", key, row, context, ident, generation
    if row["generation"] != generation:
        return "bad", key, row, context, ident, generation
    if stable and not set(old_refs).intersection(stable):
        return "bad", key, row, context, ident, generation
    if not stable and canonical not in old_refs:
        return "bad", key, row, context, ident, generation
    if row["state"] == "claimed":
        # A claimed row survives a crash in storage while its in-flight lease
        # expires on reconcile.  A dead claim can never be claimed again, yet
        # no path releases it: keep the row claimed only while the owning run
        # is live (matching in-flight runId with an unexpired lease) or the
        # run durably recorded this target's outcome under the same runId
        # (sent_unverified/confirmed/failed: the recorded outcome itself
        # decides whether Enter may still be dispatched).  Anything else is
        # a fossil claim that would starve the day's retry — release it back
        # to waiting.
        live_state = streak_state.target_state(account, target, now)
        if isinstance(live_state, dict):
            state_run = str(live_state.get("runId") or "")
            owned = bool(state_run) and state_run == str(row.get("runId") or "")
            lease = streak_state._parse_time(
                live_state.get("leaseExpiresAt"), now.tzinfo)
            live_owner = (owned
                          and live_state.get("status") == streak_state.STATE_IN_FLIGHT
                          and lease is not None and lease > now)
            outcome_owner = owned and live_state.get("status") in {
                streak_state.STATE_SENT_UNVERIFIED,
                streak_state.STATE_SEND_CONFIRMED,
                streak_state.STATE_STREAK_VERIFIED,
                streak_state.STATE_FAILED_RETRYABLE,
                streak_state.STATE_FAILED_TERMINAL,
            }
        else:
            live_owner = outcome_owner = False
        if not live_owner and not outcome_owner:
            row["state"] = "waiting"
            row.pop("claimedAt", None)
            row.pop("runId", None)
    # Preserve every observed stable alias after a verified overlap.  This is
    # what lets a later secUid upgrade find a peerUid-keyed queue row.
    row["identityRefs"] = list(dict.fromkeys(old_refs + refs))
    row["canonicalRef"] = canonical
    return "current", key, row, context, ident, generation


def target_entry(account, target, now):
    if not enabled():
        return {}
    status, _, row, *_ = _find(account, target, now)
    return dict(row) if status == "current" else ({} if status in {"missing", "stale"} else None)


def _iso(value):
    return value.isoformat(timespec="seconds")


def _source(value, context, now):
    parsed = _parse(value)
    return parsed if parsed and parsed <= now and parsed.astimezone(context[0]).date().isoformat() == context[3] else None


def schedule_target(account, target, now, source_at, kind):
    if not enabled() or kind not in {"refusal", "unsent"}:
        return None
    status, key, old, context, ident, generation = _find(account, target, now)
    if status == "bad" or context is None:
        return None
    source = _source(source_at, context, now)
    if source is None:
        return None
    if status == "current":
        old_source = _parse(old["sourceAt"])
        same_second_first_refusal = (source == old_source and old['state'] == 'claimed'
                                     and old['kind'] == 'unsent' and kind == 'refusal')
        if (source < old_source or old["state"] == "done"
                or (source == old_source and not same_second_first_refusal)):
            return dict(old)
        if old["state"] == "claimed" and (kind != "refusal" or source < _parse(old["claimedAt"])):
            return None
    bucket = account.setdefault(KEY, {})
    if status == "stale":
        del bucket[key]
    canonical, refs, _ = ident
    if status == "current":
        refs = list(dict.fromkeys(old["identityRefs"] + refs))
    next_at = source if kind == "unsent" else source + timedelta(minutes=random.randint(45, 90))
    row = {"day": context[3], "timezone": context[1], "generation": generation, "sourceAt": _iso(source),
           "nextAttemptAt": _iso(next_at), "kind": kind, "state": "waiting", "sequence": old.get("sequence", 0) if status == "current" else 0,
           _RETRY_ATTEMPTS: _retry_attempts(old) if status == "current" else 0,
           "identityRefs": refs, "canonicalRef": canonical}
    if status == "current" and key != canonical:
        del bucket[key]
    bucket[canonical] = row
    return dict(row)


def due(account, target, now):
    if _risk_pause_blocks_queue(account, now):
        return False
    config = get_config(force_reload=True)
    if not enabled(config) or not allowed_now(now, config=config):
        return False
    status, _, row, *_ = _find(account, target, now)
    return (status == "current" and row["state"] == "waiting"
            and _parse(row["nextAttemptAt"]) <= now
            and get_automatic_retry_block_reason(row, now, config=config) is None)


def reserve(account, target, now, run_id, first=False):
    if _risk_pause_blocks_queue(account, now):
        return None
    config = get_config(force_reload=True)
    if not enabled(config) or not allowed_now(now, config=config) or not isinstance(run_id, str) or not run_id:
        return None
    status, key, row, context, ident, generation = _find(account, target, now)
    if first and status not in {"missing", "stale"}:
        return None
    if first and status in {"missing", "stale"}:
        canonical, refs, _ = ident
        if status == "stale":
            del account.setdefault(KEY, {})[key]
        row = {"day": context[3], "timezone": context[1], "generation": generation, "sourceAt": _iso(now), "nextAttemptAt": _iso(now), "kind": "unsent", "state": "waiting", "sequence": 0, _RETRY_ATTEMPTS: 0, "identityRefs": refs, "canonicalRef": canonical}
        account.setdefault(KEY, {})[canonical] = row
        status = "current"
    if (status != "current" or row["state"] != "waiting" or (not first and _parse(row["nextAttemptAt"]) > now)
            or get_automatic_retry_block_reason(row, now, config=config) is not None):
        return None
    row.update({"state": "claimed", "claimedAt": _iso(now.astimezone(timezone.utc)), "runId": run_id,
                "sequence": row["sequence"] + 1,
                _RETRY_ATTEMPTS: _retry_attempts(row) + (row["kind"] == "refusal")})
    canonical = ident[0]
    return {"canonicalRef": canonical, "runId": run_id, "sequence": row["sequence"], "day": row["day"], "generation": generation}


def reservation_matches(account, target, now, run_id, token):
    if _risk_pause_blocks_queue(account, now):
        return False
    config = get_config(force_reload=True)
    if not enabled(config) or not allowed_now(now, config=config) or not isinstance(token, dict) or not isinstance(run_id, str):
        return False
    status, _, row, _, ident, generation = _find(account, target, now)
    if status != "current" or row["state"] != "claimed" or row.get("runId") != run_id:
        return False
    if row["kind"] == "refusal" and _automatic_retry_block_reason(row, now, config, reserved=True) is not None:
        return False
    return all((token.get("canonicalRef") == ident[0], token.get("runId") == run_id, token.get("sequence") == row["sequence"], token.get("day") == row["day"], token.get("generation") == generation))


def finish_target(account, target, now):
    if not enabled():
        return None
    status, _, row, *_ = _find(account, target, now)
    if status != "current":
        return None
    row.update({"state": "done", "doneAt": _iso(now.astimezone(timezone.utc))})
    return dict(row)


def _account_row(account, now):
    context = _ctx(now)
    row = account.get(ACCOUNT_KEY) if isinstance(account, dict) else None
    if row is None:
        return "missing", None, context
    if context is None or not isinstance(row, dict) or row.get("timezone") != context[1] or not isinstance(row.get("day"), str) or row.get("category") not in _ACCOUNT_CATEGORIES:
        return "bad", row, context
    source, next_at = _parse(row.get("sourceAt")), _parse(row.get("nextAttemptAt"))
    if source is None or next_at is None or next_at < source or source > now or source.astimezone(context[0]).date().isoformat() != row["day"]:
        return "bad", row, context
    return ("current" if row["day"] == context[3] else "stale"), row, context


def schedule_account(account, now, source_at, category):
    if not enabled() or category not in _ACCOUNT_CATEGORIES:
        return None
    status, old, context = _account_row(account, now)
    if status == "bad" or context is None:
        return None
    source = _source(source_at, context, now)
    if source is None:
        return None
    if status == "current" and source <= _parse(old["sourceAt"]):
        return dict(old)
    row = {"day": context[3], "timezone": context[1], "sourceAt": _iso(source), "nextAttemptAt": _iso(source + timedelta(minutes=random.randint(45, 90))), "category": category}
    account[ACCOUNT_KEY] = row
    return dict(row)


def account_blocked(account, now):
    if not enabled():
        return False
    status, row, _ = _account_row(account, now)
    return status == "bad" or (status == "current" and _parse(row["nextAttemptAt"]) > now)
