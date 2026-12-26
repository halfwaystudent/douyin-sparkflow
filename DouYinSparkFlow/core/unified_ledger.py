"""Pure policy for the unified scheduler's local windows and account ledger.

The caller owns the clock, stable account/target identifiers, the live login
snapshot, and all locking and storage. Account records returned here are JSON
objects (empty means no fault); apply updates under the caller's lock after
checking that the operation still belongs to the live login generation.
"""
from datetime import date, datetime, time, timedelta, timezone, tzinfo
from hashlib import sha256
import json
import re
from zoneinfo import ZoneInfo


_MINUTE = timedelta(minutes=1)
_HHMM = re.compile(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]|24:00")
STARTUP_RESERVE = timedelta(minutes=2)
IN_FLIGHT_GRACE = timedelta(minutes=2)

# Account/session-wide causes only. In particular a single target's identity,
# send refusal, or unconfirmed send says nothing about the account's health.
_LOGIN_FAULTS = frozenset({
    "account_identity_mismatch",
    "browser_login_required",
    "cookie_auth_missing",
    "cookie_format_invalid",
    "expired_cookies",
    "identity_confirmation_invalid",
    "identity_confirmation_required",
    "identity_unverified",
    "login_required",
    "login_verification_pending",
    "missing_cookies",
    "protocol_login_required",
})
_TRANSIENT_FAULTS = frozenset({
    "browser_account_timeout",
    "browser_capacity",
    "browser_page_unavailable",
    "browser_resource_unavailable",
    "browser_stage_timeout",
    "browser_timeout",
    "chat_input_timeout",
    "douyin_unreachable",
    "friend_list_container_missing",
    "friend_list_incomplete",
    "friend_list_timeout",
    "friend_list_unavailable",
    "navigation_failed",
    "navigation_timeout",
    "network_unavailable",
    "page_crashed",
    "protocol_sender_failed",
    "service_unavailable",
    "timeout",
})


def _day(value: date | str) -> date:
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    if isinstance(value, str):
        parsed = date.fromisoformat(value)
        if parsed.isoformat() == value:
            return parsed
    raise ValueError("day must be a date or YYYY-MM-DD")


def _zone(value: tzinfo | str) -> tzinfo:
    if isinstance(value, str):
        return ZoneInfo(value)
    if isinstance(value, tzinfo):
        return value
    raise TypeError("zone must be a tzinfo or IANA zone key")


def _minutes(value: str) -> int:
    if not isinstance(value, str) or not _HHMM.fullmatch(value):
        raise ValueError("window times must be HH:MM (24:00 allowed)")
    hour, minute = map(int, value.split(":"))
    return hour * 60 + minute


def _boundary(day: date, zone: tzinfo, minutes: int, *, closing: bool) -> datetime:
    wall = datetime.combine(day, time.min) + minutes * _MINUTE
    # Round-trip both folds: a guessed offset inside a spring gap does not
    # round-trip. Snap a missing wall time forward to the first valid minute,
    # also handling zones that skip a whole civil day.
    for _ in range(24 * 60 + 1):
        candidates = set()
        for fold in (0, 1):
            local = wall.replace(tzinfo=zone, fold=fold)
            utc = local.astimezone(timezone.utc)
            if utc.astimezone(zone).replace(tzinfo=None) == wall:
                candidates.add(utc)
        if candidates:
            # Full-day windows share their midnight boundary with the next
            # day's opening even when local midnight occurs twice.
            return max(candidates) if closing and minutes < 24 * 60 else min(candidates)
        wall += _MINUTE
    raise ValueError("no valid local minute at or after the window boundary")


def window_opening(day: date | str, zone: tzinfo | str, start: str) -> datetime:
    """Resolve a local opening to UTC, using the first occurrence in a fold."""
    return _boundary(_day(day), _zone(zone), _minutes(start), closing=False)


def window_deadline(day: date | str, zone: tzinfo | str, end: str) -> datetime:
    """Resolve the exclusive end to UTC: last fold, or next opening for 24:00."""
    return _boundary(_day(day), _zone(zone), _minutes(end), closing=True)


def interval_minutes(config):
    value = (config.get('dailySendWindow') or {}).get('scheduleIntervalMinutes', 20)
    if isinstance(value, bool) or not str(value).isdigit() or not 1 <= int(value) <= 1440:
        raise ValueError('invalid scheduleIntervalMinutes')
    return int(value)


def last_batch(opening, deadline, step):
    # Reserve startup time. A very short window still has its opening batch.
    return opening + max(0, (deadline - opening - STARTUP_RESERVE) // step) * step


def slot_at(day: date | str, zone: tzinfo | str, start: str, end: str,
            account_ref: str, target_key: str, *, interval_minutes: int = 20) -> datetime:
    """Choose a stable account-window batch in [opening, deadline), in UTC.

    One window is anchored to one schedule day: use 24:00 for its following
    midnight. Empty/inverted windows raise ValueError rather than spill into
    another day. The supplied account and target identifiers are used exactly
    as passed; the hash does not read names, mutable config, or global state.
    """
    schedule_day, local_zone = _day(day), _zone(zone)
    start_minutes, end_minutes = _minutes(start), _minutes(end)
    if start_minutes >= end_minutes:
        raise ValueError("window end must be later than start on its schedule day")
    opening = _boundary(schedule_day, local_zone, start_minutes, closing=False)
    deadline = _boundary(schedule_day, local_zone, end_minutes, closing=True)
    if opening >= deadline:
        raise ValueError("window has no elapsed time on its schedule day")
    if not all(isinstance(key, str) and key for key in (account_ref, target_key)):
        raise ValueError("slot requires nonempty string account and target identities")
    step = interval_minutes * _MINUTE
    slots = (last_batch(opening, deadline, step) - opening) // step + 1
    seed = json.dumps([schedule_day.isoformat(), account_ref, target_key], separators=(",", ":"))
    index = int.from_bytes(sha256(seed.encode("ascii")).digest(), "big") % slots
    return opening + index * step


def classify_account_fault(category: str | None) -> str | None:
    """Classify a normalized failure code, not a target result or error text."""
    if not isinstance(category, str):
        return None
    if category in _LOGIN_FAULTS:
        return "login"
    if category in _TRANSIENT_FAULTS:
        return "transient"
    return None


def _utc(now: datetime) -> datetime:
    if not isinstance(now, datetime) or now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("an aware datetime is required")
    return now.astimezone(timezone.utc)


def _generation(generation: str | None) -> str:
    if generation is None:
        return ""
    if not isinstance(generation, str):
        raise TypeError("login generation must be an opaque string or None")
    return generation


def _login_paused(state: dict, generation: str) -> bool:
    return state.get("kind") == "login" and (
        not generation or generation == state.get("generation"))


def account_fault(state: dict | None, *, day: date | str, now: datetime,
                  category: str, generation: str | None) -> dict:
    """Record a login fault or the next account-wide transient failure.

    One or two consecutive transient failures in the schedule day wait 20 or
    40 real minutes. The third pauses that schedule day. The JSON shape is
    kind/category/count/day/until/generation, with an ISO UTC until for a
    running cooldown and None for a pause. Target-only failures are a no-op.
    """
    current = dict(state or {})
    kind = classify_account_fault(category)
    if kind is None:
        return current
    schedule_day, utc_now = _day(day).isoformat(), _utc(now)
    active_generation = _generation(generation)
    if _login_paused(current, active_generation):
        return current
    count, until = 1, None
    if kind == "transient":
        if current.get("kind") == "transient" and current.get("day") == schedule_day:
            if current["count"] >= 3:
                return current
            count += current["count"]
        if count < 3:
            until = (utc_now + timedelta(minutes=20 * count)).isoformat()
    return {"kind": kind, "category": category, "count": count,
            "day": schedule_day, "until": until, "generation": active_generation}


def account_block(state: dict | None, *, day: date | str, now: datetime,
                  generation: str | None) -> str | None:
    """Return ``login``, ``cooldown``, ``paused`` or None for the given pass.

    A timed cooldown is account-wide even across midnight until its instant
    expires. A terminal transient pause is tied only to its schedule day.
    Login pauses survive schedule day changes and missing generation values.
    """
    current = state or {}
    schedule_day, utc_now = _day(day).isoformat(), _utc(now)
    if _login_paused(current, _generation(generation)):
        return "login"
    if current.get("kind") != "transient":
        return None
    if current["count"] >= 3:
        return "paused" if current.get("day") == schedule_day else None
    if utc_now < _utc(datetime.fromisoformat(current["until"])):
        return "cooldown"
    return None


def account_healthy(state: dict | None, *, day: date | str, generation: str | None) -> dict:
    """Clear a temporary transient record after proving the matching session healthy.

    A healthy result from another day or generation is not evidence for this
    record, and cannot lift a terminal pause or substitute for a fresh login.
    """
    current = dict(state or {})
    if (current.get("kind") == "transient" and current.get("day") == _day(day).isoformat()
            and current.get("generation") == _generation(generation) and current["count"] < 3):
        return {}
    return current
