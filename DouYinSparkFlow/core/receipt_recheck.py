"""One-shot delayed browser readback for receipts and native emoji.

The queue is stored on each account as ``receipt_recheck_queue``.  A queue row
contains timing, bounded counters and digests only: never message text, a raw
receipt, cookies/tokens, a target name/ref, or a conversation id.  The browser
worker is deliberately incapable of sending: its route guard permits safe
methods and the two existing read-init allowlists, explicitly blocks IM sends,
read marks and action reports, and closes every WebSocket.

Public integration points:

* :func:`enqueue_on_receipt_only` -- call inside the same ``update_user_data``
  mutator that writes a receipt-only history row.
* :func:`claim_due_job`, :func:`mark_worker_started`, :func:`requeue_job`,
  :func:`bypass_job`, :func:`done_job`, :func:`confirm_job_cas` -- durable queue
  primitives.
* :class:`ReceiptRecheckDispatcher` / :func:`dispatch_once` -- one claim, one
  async worker, then return.

Only a crash before ``mark_worker_started`` may be recovered, once.  Every
browser/navigation/login/identity/DOM/cleanup result is terminal and leaves the
original receipt-only send outcome untouched unless the final CAS confirms it.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import random
import re
import uuid
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable, Mapping, Optional
from urllib.parse import urlsplit

from filelock import FileLock, Timeout as FileLockTimeout

from core import streak_state
from utils.config import update_user_data

logger = logging.getLogger("app")

QUEUE_KEY = "receipt_recheck_queue"
QUEUE_VERSION = 1
SOURCE = "browser_delayed_own_bubble_metadata"
MIN_DELAY_SECONDS = 60
MAX_DELAY_SECONDS = 120
# Allow for slow IM mounts and three bounded cleanup calls before lease expiry.
DEFAULT_LEASE_SECONDS = 95
MAX_TERMINAL_ROWS = 48
WORKER_BUDGET_SECONDS = 75
DOM_POLL_SECONDS = 0.35
DOM_POLL_BUDGET_SECONDS = 7.0
# A delayed corroboration is useful only close to its 60–120 second due time.
# Give the one-shot dispatcher one additional minute, then terminally bypass.
MAX_JOB_AGE_SECONDS = 60

_STATUS_PENDING = "pending"
_STATUS_LEASED = "leased"
_STATUS_BYPASSED = "bypassed"
_STATUS_DONE = "done"
_TERMINAL = frozenset({_STATUS_BYPASSED, _STATUS_DONE})
_RECEIPT_HISTORY_STATUS = "sent_receipt_only"
_RECEIPT_LEVEL = "receipt_only"

_GROUP_PREFIXES = ("群聊：", "群聊:")
# Duplicated from the existing read-only modules so importing the request guard
# never imports Playwright/browser code (and therefore stays unit-testable).
_REFRESH_POST_ALLOWLIST = frozenset(
    {
        ("imapi.douyin.com", "/v1/message/get_message_by_init"),
        ("imapi.douyin.com", "/v1/message/get_user_message"),
        ("imapi.douyin.com", "/v1/stranger/get_conversation_list"),
        ("creator.douyin.com", "/web/api/v1/im/token"),
        ("creator.douyin.com", "/aweme/v1/creator/im/user_detail"),
        ("creator.douyin.com", "/aweme/v1/creator/relation/multi/is/follower"),
        ("creator.douyin.com", "/passport/user_info/get_sec_ts"),
        ("creator.douyin.com", "/ttwid/check"),
    }
)
_SAAS_POST_ALLOWLIST = frozenset(
    {
        ("abtestvm.bytedance.com", "/service/2/abtest_config"),
        ("creator.amemv.com", "/api/v1/workspace/feature_gates/values"),
        ("www.douyin.com", "/aweme/v1/web/im/user/info"),
        ("www.douyin.com", "/aweme/v1/web/im/user/active/status"),
    }
)
_HEX_DIGEST = re.compile(r"^[0-9a-fA-F]{24,128}$")
_REASON = re.compile(r"^[a-z0-9_]{1,64}$")


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _as_utc(value: Any, *, default: Optional[datetime] = None) -> Optional[datetime]:
    if isinstance(value, datetime):
        parsed = value
    elif value:
        raw = str(value).strip()
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        try:
            parsed = datetime.fromisoformat(raw)
        except (TypeError, ValueError):
            return default
    else:
        return default
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat(timespec="seconds")


def _millis(value: Any) -> Optional[int]:
    if isinstance(value, bool):
        return None
    try:
        number = int(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if 0 < number < 10**15 else None


def _bounded_length(value: Any) -> Optional[int]:
    if isinstance(value, bool):
        return None
    try:
        number = int(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if 0 <= number <= 10000 else None


def _account_material(account: Mapping[str, Any]) -> str:
    return str(account.get("account_ref") or account.get("unique_id") or "")


def _digest(domain: str, account: Mapping[str, Any], value: Any) -> str:
    material = "\0".join((domain, _account_material(account), str(value or "")))
    return hashlib.sha256(material.encode("utf-8", errors="strict")).hexdigest()


def target_digest(account: Mapping[str, Any], target_ref: Any) -> str:
    """Persistent one-way target identity used by queue rows."""
    return _digest("receipt-recheck-target-v1", account, target_ref)


def _target_binding_digest(
    account: Mapping[str, Any], target_name: Any, kind: str, identity_ref: str
) -> str:
    if kind == "group":
        material = "group\0" + identity_ref
    else:
        binding = streak_state.target_uid_binding(dict(account), str(target_name or ""))
        material = "friend\0{}\0{}\0{}".format(
            str(binding.get("uid") or ""),
            str(binding.get("secUid") or ""),
            identity_ref,
        )
    return _digest("receipt-recheck-binding-v1", account, material)


def _configured_target_for_job(
    account: dict[str, Any], job: Mapping[str, Any]
) -> Optional[tuple[str, str]]:
    expected_target = str(job.get("targetDigest") or "")
    expected_binding = str(job.get("targetBindingDigest") or "")
    kind = str(job.get("targetKind") or "")
    matches: list[tuple[str, str]] = []
    for configured in account.get("targets") or []:
        name = str(configured or "").strip()
        candidate_kind, ref = _identity_ref(account, name)
        if (
            candidate_kind == kind
            and ref
            and target_digest(account, ref) == expected_target
            and _target_binding_digest(account, name, candidate_kind, ref)
            == expected_binding
        ):
            matches.append((name, ref))
    unique = list(dict.fromkeys(matches))
    return unique[0] if len(unique) == 1 else None


def fingerprint_identifier(account: Mapping[str, Any], value: Any) -> Optional[str]:
    """Hash one raw in-memory client/server id before it touches the queue."""
    if value is None:
        return None
    text = str(value).strip()
    if not text or len(text) > 512:
        return None
    return _digest("receipt-recheck-message-id-v1", account, text)


def _validated_fingerprint(value: Any) -> Optional[str]:
    """Validate one internal, already domain-separated queue fingerprint."""
    text = str(value or "").strip().lower()
    return text if re.fullmatch(r"[0-9a-f]{64}", text) else None


def _fingerprint_projection(account: Mapping[str, Any], value: Any) -> Optional[str]:
    """Domain-separate an upstream SHA-256 receipt fingerprint."""
    text = str(value or "").strip().lower()
    if not re.fullmatch(r"[0-9a-f]{64}", text):
        return None
    return _digest("receipt-recheck-upstream-fingerprint-v1", account, text)


def _identifier_fingerprints(account: Mapping[str, Any], value: Any) -> set[str]:
    """Accepted transient projections for DOM ids (nothing here is logged)."""
    if value is None:
        return set()
    text = str(value).strip()
    if not text or len(text) > 512:
        return set()
    raw_projection = _digest("receipt-recheck-message-id-v1", account, text)
    upstream = hashlib.sha256(text.encode("utf-8", errors="strict")).hexdigest()
    upstream_projection = _fingerprint_projection(account, upstream)
    return {value for value in (raw_projection, upstream_projection) if value}


def _login_digest(account: Mapping[str, Any]) -> str:
    return _digest(
        "receipt-recheck-login-v1", account, str(account.get("login_generation") or "")
    )


def _parse_target(target_name: Any) -> tuple[str, str]:
    raw = str(target_name or "").strip()
    for prefix in _GROUP_PREFIXES:
        if raw.startswith(prefix):
            return "group", raw[len(prefix):].strip()
    return "friend", raw


def _bound_group_id(account: Mapping[str, Any], target_name: Any) -> Optional[str]:
    kind, visible = _parse_target(target_name)
    if kind != "group" or not visible:
        return None
    bindings = account.get("group_target_bindings")
    if not isinstance(bindings, dict):
        return None
    wanted = visible.casefold()
    matches = []
    for configured, value in bindings.items():
        other_kind, other_visible = _parse_target(configured)
        candidate = str(value or "")
        if (
            other_kind == "group"
            and other_visible.casefold() == wanted
            and candidate.isdigit()
            and 10 <= len(candidate) <= 25
        ):
            matches.append(candidate)
    return matches[0] if len(set(matches)) == 1 else None


def _identity_ref(account: dict[str, Any], target_name: Any) -> tuple[str, str]:
    kind, _visible = _parse_target(target_name)
    if kind == "group":
        bound = _bound_group_id(account, target_name)
        return kind, f"group:{bound}" if bound else ""
    scratch = deepcopy(account)
    ref = streak_state.resolve_target_ref(scratch, str(target_name or ""))
    # Delayed friend selection is allowed only with an existing stable binding.
    binding = streak_state.target_uid_binding(scratch, str(target_name or ""))
    if not binding or not binding.get("uid") or not binding.get("secUid"):
        return kind, ""
    if not str(ref).startswith(("sec:", "peer:", "conversation:")):
        return kind, ""
    return kind, str(ref)


def _history_key_for_enqueue(
    account: dict[str, Any], target_name: str, sent_at: Optional[str], *, native=False
) -> Optional[str]:
    history = account.get("message_history")
    if not isinstance(history, dict):
        return None
    candidates: list[str] = []
    if target_name in history:
        candidates.append(target_name)
    scratch = deepcopy(account)
    ref = streak_state.resolve_target_ref(scratch, target_name)
    if ref in history and ref not in candidates:
        candidates.append(ref)
    for key, entry in history.items():
        if key in candidates or not isinstance(entry, dict):
            continue
        if streak_state.target_keys_match(scratch, key, target_name):
            candidates.append(key)
    accepted = []
    for key in candidates:
        entry = history.get(key)
        if not isinstance(entry, dict):
            continue
        if (
            entry.get("status") == (streak_state.STATE_SENT_UNVERIFIED if native else _RECEIPT_HISTORY_STATUS)
            and entry.get("confirmationLevel") == ("weak" if native else _RECEIPT_LEVEL)
            and (not native or entry.get("confirmationSource") == "native_emoji_pending")
            and (not sent_at or str(entry.get("sentAt") or "") == sent_at)
        ):
            accepted.append(key)
    return accepted[0] if len(accepted) == 1 else None


def _state_key_for_enqueue(
    account: dict[str, Any], target_name: str, sent_at: str
) -> Optional[str]:
    states = account.get("target_states")
    if not isinstance(states, dict):
        return None
    scratch = deepcopy(account)
    expected_ref = streak_state.resolve_target_ref(scratch, target_name)
    if expected_ref in states and isinstance(states[expected_ref], dict):
        return expected_ref
    matches = [
        key
        for key, state in states.items()
        if isinstance(state, dict)
        and str(state.get("sentAt") or "") == sent_at
        and str(state.get("targetRef") or key) == expected_ref
    ]
    return matches[0] if len(matches) == 1 else None


def _queue(account: dict[str, Any], *, create: bool = False) -> dict[str, dict[str, Any]]:
    value = account.get(QUEUE_KEY)
    if isinstance(value, dict):
        return value
    if create:
        value = {}
        account[QUEUE_KEY] = value
        return value
    return {}


def _prune_queue(queue: dict[str, dict[str, Any]]) -> None:
    terminal = sorted(
        (
            (str(job.get("completedAt") or job.get("updatedAt") or ""), key)
            for key, job in queue.items()
            if isinstance(job, dict) and job.get("status") in _TERMINAL
        ),
        reverse=True,
    )
    for _when, key in terminal[MAX_TERMINAL_ROWS:]:
        queue.pop(key, None)


def enqueue_on_receipt_only(
    account: dict[str, Any],
    target_name: str,
    *,
    sent_at: Any = None,
    native_observation: Optional[dict] = None,
    receipt_emoji: Optional[str] = None,
    baseline_client_id: Any = None,
    baseline_client_fingerprint: Any = None,
    baseline_created_ms: Any = None,
    dispatch_ms: Any = None,
    dispatched_at_ms: Any = None,
    receipt_client_fingerprint: Any = None,
    receipt_server_fingerprint: Any = None,
    receipt_client_id: Any = None,
    receipt_server_id: Any = None,
    now: Optional[datetime] = None,
    delay_seconds: Optional[int] = None,
    attempt_id: Optional[str] = None,
) -> Optional[dict[str, Any]]:
    """Enqueue one delayed check while the caller owns the account-data lock.

    The history must be receipt-only or have a pending native observation.
    The function mutates only
    ``account`` and returns the minimized queue row (or ``None`` when the row is
    not safely identifiable).  ``baseline_client_id`` and the ``receipt_*_id``
    compatibility parameters are immediately fingerprinted; callers should
    prefer the explicit ``*_fingerprint`` parameters or
    :func:`fingerprint_identifier`.
    """
    if not isinstance(account, dict):
        return None
    now = _as_utc(now, default=_utc_now()) or _utc_now()
    target_name = str(target_name or "").strip()
    kind, identity_ref = _identity_ref(account, target_name)
    if not target_name or not identity_ref:
        return None

    raw_sent_at = str(sent_at or "").strip()
    native = native_observation is not None and receipt_emoji is None
    key = _history_key_for_enqueue(account, target_name, raw_sent_at or None, native=native)
    if key is None:
        return None
    history = account["message_history"][key]
    raw_sent_at = str(history.get("sentAt") or raw_sent_at).strip()
    sent_time = _as_utc(raw_sent_at)
    if sent_time is None:
        return None
    state_key = _state_key_for_enqueue(account, target_name, raw_sent_at)
    if state_key is None:
        return None
    state = account["target_states"][state_key]
    if _manual_reset_present(history) or _manual_reset_present(state):
        return None

    if delay_seconds is None:
        delay = random.SystemRandom().randint(MIN_DELAY_SECONDS, MAX_DELAY_SECONDS)
    else:
        try:
            delay = int(delay_seconds)
        except (TypeError, ValueError, OverflowError):
            return None
        if not MIN_DELAY_SECONDS <= delay <= MAX_DELAY_SECONDS:
            return None

    supplied_attempt = str(attempt_id or "").strip()
    if supplied_attempt and not re.fullmatch(r"[A-Za-z0-9_-]{16,80}", supplied_attempt):
        return None
    attempt = supplied_attempt or uuid.uuid4().hex
    dispatch_value = _millis(dispatch_ms if dispatch_ms is not None else dispatched_at_ms)
    if dispatch_value is None:
        dispatch_value = int(sent_time.timestamp() * 1000)

    baseline_value = (
        _fingerprint_projection(account, baseline_client_fingerprint)
        if baseline_client_fingerprint is not None
        else fingerprint_identifier(account, baseline_client_id)
    )
    client_value = (
        _fingerprint_projection(account, receipt_client_fingerprint)
        if receipt_client_fingerprint is not None
        else fingerprint_identifier(account, receipt_client_id)
    )
    server_value = (
        _fingerprint_projection(account, receipt_server_fingerprint)
        if receipt_server_fingerprint is not None
        else fingerprint_identifier(account, receipt_server_id)
    )
    due = now + timedelta(seconds=delay)
    job: dict[str, Any] = {
        "version": QUEUE_VERSION,
        "attemptId": attempt,
        "status": _STATUS_PENDING,
        "targetKind": kind,
        "targetDigest": target_digest(account, identity_ref),
        "targetBindingDigest": _target_binding_digest(
            account, target_name, kind, identity_ref
        ),
        "loginGenerationDigest": _login_digest(account),
        "enqueuedAt": _iso(now),
        "dueAt": _iso(due),
        "expiresAt": _iso(due + timedelta(seconds=MAX_JOB_AGE_SECONDS)),
        "sentAt": raw_sent_at,
        "historyStatus": str(history.get("status") or ""),
        "stateStatus": str(state.get("status") or ""),
        "stateSentAt": str(state.get("sentAt") or ""),
        "dispatchMs": dispatch_value,
        "claimCount": 0,
        "recoveryCount": 0,
    }
    if receipt_emoji is not None:
        from core.interactive_emoji import label_for
        receipt = history.get('serverReceipt') or {}
        if (not receipt_emoji or label_for(history.get('message')) != receipt_emoji
                or not streak_state.receipt_is_strong(receipt)
                or (receipt_client_fingerprint is not None and not client_value)
                or (receipt_server_fingerprint is not None and not server_value)):
            return None
        job['nativeEmoji'] = _digest('native-emoji', account, receipt_emoji)
        # A receipt without IDs may only use the exact sticker observed at dispatch.
        # Never fall back to an arbitrary later own message or just its timestamp.
        if not (client_value or server_value):
            if not native_observation or native_observation.get('emoji') != receipt_emoji:
                return None
            for field in ('clientId', 'serverId'):
                value = native_observation.get(field)
                if valid_native_id(value):
                    job[field + 'Digest'] = fingerprint_identifier(account, value)
            if not (job.get('clientIdDigest') or job.get('serverIdDigest')):
                return None
    elif native:
        from core.interactive_emoji import label_for
        label = label_for(history.get("message"))
        if (not label or native_observation.get("emoji") != label
                or state.get("status") != streak_state.STATE_SENT_UNVERIFIED
                or state.get("sentAt") != raw_sent_at):
            return None
        job["nativeEmoji"] = _digest("native-emoji", account, label)
        for field in ("clientId", "serverId"):
            value = native_observation.get(field)
            if valid_native_id(value):
                job[field + "Digest"] = fingerprint_identifier(account, value)
        if not (job.get("clientIdDigest") or job.get("serverIdDigest")):
            return None
    baseline_at = _millis(baseline_created_ms)
    if baseline_at is not None:
        job["baselineCreatedMs"] = baseline_at
    for name, fingerprint in (
        ("baselineClientFingerprint", baseline_value),
        ("receiptClientFingerprint", client_value),
        ("receiptServerFingerprint", server_value),
    ):
        if fingerprint:
            job[name] = fingerprint

    queue = _queue(account, create=True)
    # Idempotence inside retried mutators: the same supplied attempt is exactly
    # one job, never a second delayed read.
    existing = queue.get(attempt)
    if isinstance(existing, dict):
        return deepcopy(existing)
    queue[attempt] = job
    history["receiptRecheckAttemptId"] = attempt
    history["delayedVerificationDueAt"] = job["dueAt"]
    state["receiptRecheckAttemptId"] = attempt
    state["delayedVerificationDueAt"] = job["dueAt"]
    _prune_queue(queue)
    return deepcopy(job)


# Short integration alias.
enqueue = enqueue_on_receipt_only


def _manual_reset_present(record: Mapping[str, Any]) -> bool:
    return bool(
        record.get("resetAt")
        or str(record.get("lastErrorCategory") or "") == "send_unconfirmed"
        or str(record.get("confirmationSource") or "") == "manual_reset"
    )


def _job_due(job: Mapping[str, Any], now: datetime) -> bool:
    due = _as_utc(job.get("dueAt"))
    expires = _as_utc(job.get("expiresAt"))
    return due is not None and due <= now and (expires is None or now <= expires)


def _expire_jobs(queue: dict[str, dict[str, Any]], now: datetime) -> bool:
    changed = False
    for job in queue.values():
        if not isinstance(job, dict) or job.get("status") != _STATUS_PENDING:
            continue
        expires = _as_utc(job.get("expiresAt"))
        if expires is not None and now > expires:
            job.update(
                {
                    "status": _STATUS_BYPASSED,
                    "reason": "expired",
                    "completedAt": _iso(now),
                }
            )
            changed = True
    return changed


def _lease_expired(job: Mapping[str, Any], now: datetime) -> bool:
    deadline = _as_utc(job.get("leaseUntil"))
    return deadline is None or deadline <= now


def _safe_reason(value: Any, fallback: str = "worker_error") -> str:
    reason = str(value or "").strip().lower()
    return reason if _REASON.fullmatch(reason) else fallback


def _recover_expired(queue: dict[str, dict[str, Any]], now: datetime) -> bool:
    changed = False
    for job in queue.values():
        if not isinstance(job, dict) or job.get("status") != _STATUS_LEASED:
            continue
        if not _lease_expired(job, now):
            continue
        can_recover = (
            not job.get("workerStartedAt")
            and int(job.get("claimCount") or 0) <= 1
            and int(job.get("recoveryCount") or 0) < 1
        )
        job.pop("leaseId", None)
        job.pop("leaseUntil", None)
        if can_recover:
            job["status"] = _STATUS_PENDING
            job["dueAt"] = _iso(now)
            job["recoveryCount"] = int(job.get("recoveryCount") or 0) + 1
            job["updatedAt"] = _iso(now)
        else:
            job["status"] = _STATUS_BYPASSED
            job["reason"] = "lease_expired"
            job["completedAt"] = _iso(now)
        changed = True
    return changed


@dataclass
class ReceiptRecheckClaim:
    attempt_id: str
    lease_id: str
    account: dict[str, Any] = field(repr=False)
    job: dict[str, Any]
    target_name: str = field(repr=False)
    users_path: Optional[Path] = field(default=None, repr=False)
    _started: bool = field(default=False, repr=False)

    async def start(self, *, now: Optional[datetime] = None) -> bool:
        """Durably mark the boundary after which every failure is terminal."""
        result = await asyncio.to_thread(mark_worker_started, self, now=now)
        self._started = result
        return result

    @property
    def started(self) -> bool:
        return self._started

    def public(self) -> dict[str, Any]:
        return {"attemptId": self.attempt_id, "job": deepcopy(self.job)}


def _resolve_target_name(account: dict[str, Any], job: Mapping[str, Any]) -> Optional[str]:
    resolved = _configured_target_for_job(account, job)
    return resolved[0] if resolved else None


def claim_due_job(
    *,
    path: Optional[Path] = None,
    now: Optional[datetime] = None,
    lease_seconds: int = DEFAULT_LEASE_SECONDS,
) -> Optional[ReceiptRecheckClaim]:
    """Atomically lease the earliest due job across all accounts."""
    now = _as_utc(now, default=_utc_now()) or _utc_now()
    lease_seconds = max(1, min(int(lease_seconds), 300))
    lease_id = uuid.uuid4().hex

    def mutate(accounts: list[dict[str, Any]]):
        changed = False
        candidates: list[tuple[datetime, str, int, str]] = []
        for index, account in enumerate(accounts):
            queue = _queue(account)
            changed = _recover_expired(queue, now) or changed
            changed = _expire_jobs(queue, now) or changed
            for attempt, job in queue.items():
                if not isinstance(job, dict) or job.get("status") != _STATUS_PENDING:
                    continue
                if not _job_due(job, now):
                    continue
                due = _as_utc(job.get("dueAt"))
                if due is not None:
                    candidates.append((due, str(attempt), index, str(attempt)))
        if not candidates:
            return None, changed
        _due, _sort_attempt, account_index, attempt = min(candidates)
        account = accounts[account_index]
        job = _queue(account)[attempt]
        job["status"] = _STATUS_LEASED
        job["leaseId"] = lease_id
        job["leasedAt"] = _iso(now)
        job["leaseUntil"] = _iso(now + timedelta(seconds=lease_seconds))
        job["claimCount"] = int(job.get("claimCount") or 0) + 1
        job["updatedAt"] = _iso(now)
        return {"account": deepcopy(account), "job": deepcopy(job)}, True

    payload = update_user_data(mutate, path=path, force_reload=True, timeout=5)
    if not isinstance(payload, dict):
        return None
    account = payload["account"]
    job = payload["job"]
    target_name = _resolve_target_name(account, job)
    return ReceiptRecheckClaim(
        attempt_id=str(job["attemptId"]),
        lease_id=str(job["leaseId"]),
        account=account,
        job=job,
        target_name=target_name or "",
        users_path=Path(path) if path is not None else None,
    )


claim = claim_due_job
lease = claim_due_job


def _mutate_claim(
    claim: ReceiptRecheckClaim,
    mutator: Callable[[dict[str, Any], dict[str, Any]], tuple[Any, bool]],
    *,
    now: Optional[datetime] = None,
    allow_expired_prestart: bool = False,
):
    mutation_time = _as_utc(now, default=_utc_now()) or _utc_now()

    def apply(accounts: list[dict[str, Any]]):
        matches = []
        for account in accounts:
            job = _queue(account).get(claim.attempt_id)
            if (
                isinstance(job, dict)
                and job.get("status") == _STATUS_LEASED
                and str(job.get("leaseId") or "") == claim.lease_id
                and (
                    not _lease_expired(job, mutation_time)
                    or (allow_expired_prestart and not job.get("workerStartedAt"))
                )
            ):
                matches.append((account, job))
        if len(matches) != 1:
            return None, False
        return mutator(*matches[0])

    return update_user_data(
        apply, path=claim.users_path, force_reload=True, timeout=5
    )


def mark_worker_started(
    claim: ReceiptRecheckClaim, *, now: Optional[datetime] = None
) -> bool:
    now = _as_utc(now, default=_utc_now()) or _utc_now()

    def mutate(_account, job):
        if _lease_expired(job, now):
            return False, False
        if job.get("workerStartedAt"):
            return True, False
        job["workerStartedAt"] = _iso(now)
        job["updatedAt"] = _iso(now)
        return True, True

    return _mutate_claim(claim, mutate, now=now) is True


def requeue_job(
    claim: ReceiptRecheckClaim, *, now: Optional[datetime] = None
) -> bool:
    """Recover exactly one pre-start worker crash."""
    now = _as_utc(now, default=_utc_now()) or _utc_now()

    def mutate(_account, job):
        allowed = (
            not job.get("workerStartedAt")
            and int(job.get("claimCount") or 0) <= 1
            and int(job.get("recoveryCount") or 0) < 1
        )
        if not allowed:
            job.update(
                {
                    "status": _STATUS_BYPASSED,
                    "reason": "worker_crash",
                    "completedAt": _iso(now),
                }
            )
        else:
            job.update(
                {
                    "status": _STATUS_PENDING,
                    "dueAt": _iso(now),
                    "recoveryCount": int(job.get("recoveryCount") or 0) + 1,
                    "updatedAt": _iso(now),
                }
            )
        job.pop("leaseId", None)
        job.pop("leaseUntil", None)
        return allowed, True

    return _mutate_claim(
        claim, mutate, now=now, allow_expired_prestart=True
    ) is True


requeue = requeue_job


def _terminal_claim(
    claim: ReceiptRecheckClaim,
    *,
    status: str,
    reason: str,
    now: Optional[datetime] = None,
    evidence: Optional[Mapping[str, Any]] = None,
) -> bool:
    now = _as_utc(now, default=_utc_now()) or _utc_now()
    reason = _safe_reason(reason, "completed")

    def mutate(_account, job):
        job.update({"status": status, "reason": reason, "completedAt": _iso(now)})
        job.pop("leaseId", None)
        job.pop("leaseUntil", None)
        if evidence:
            job["evidence"] = _safe_evidence(evidence)
        return True, True

    return _mutate_claim(claim, mutate, now=now) is True


def bypass_job(
    claim: ReceiptRecheckClaim,
    reason: str,
    *,
    now: Optional[datetime] = None,
) -> bool:
    return _terminal_claim(
        claim, status=_STATUS_BYPASSED, reason=reason, now=now
    )


bypass = bypass_job


def done_job(
    claim: ReceiptRecheckClaim,
    reason: str = "no_match",
    *,
    now: Optional[datetime] = None,
    evidence: Optional[Mapping[str, Any]] = None,
) -> bool:
    return _terminal_claim(
        claim, status=_STATUS_DONE, reason=reason, now=now, evidence=evidence
    )


done = done_job


def _records_with_attempt(
    mapping: Any, attempt_id: str
) -> list[tuple[str, dict[str, Any]]]:
    if not isinstance(mapping, dict):
        return []
    return [
        (str(key), value)
        for key, value in mapping.items()
        if isinstance(value, dict)
        and str(value.get("receiptRecheckAttemptId") or "") == attempt_id
    ]


def _safe_evidence(value: Mapping[str, Any]) -> dict[str, Any]:
    """Strict evidence closed set; ``{}`` means invalid/unusable."""
    if not isinstance(value, Mapping):
        return {}
    created = _millis(value.get("matchedCreatedMs"))
    basis = str(value.get("matchBasis") or "")
    client = _validated_fingerprint(value.get("clientIdDigest"))
    server = _validated_fingerprint(value.get("serverIdDigest"))
    if created is None or basis not in {"receipt_id", "unique_post_baseline", "native_emoji"}:
        return {}
    if not client and not server:
        return {}
    result: dict[str, Any] = {
        "matchedCreatedMs": created,
        "matchBasis": basis,
        "clientIdPresent": value.get("clientIdPresent") is True,
        "serverIdPresent": value.get("serverIdPresent") is True,
    }
    if client:
        result["clientIdDigest"] = client
    if server:
        result["serverIdDigest"] = server
    return result


def _evidence_matches_job(
    job: Mapping[str, Any], evidence: Mapping[str, Any]
) -> bool:
    if not evidence:
        return False
    dispatch = _millis(job.get("dispatchMs"))
    enqueued = _as_utc(job.get("enqueuedAt"))
    created = _millis(evidence.get("matchedCreatedMs"))
    if dispatch is None or enqueued is None or created is None:
        return False
    if not dispatch - 5_000 <= created <= int(enqueued.timestamp() * 1000) + 5_000:
        return False
    basis = evidence.get("matchBasis")
    observed = {
        value
        for value in (
            evidence.get("clientIdDigest"),
            evidence.get("serverIdDigest"),
        )
        if value
    }
    if job.get("nativeEmoji"):
        if basis != "native_emoji" or not evidence.get("serverIdDigest") or created < dispatch - 1000:
            return False
        if job.get('receiptClientFingerprint') or job.get('receiptServerFingerprint'):
            return all(not job.get(key) or job[key] == evidence.get(field)
                       for key, field in (('receiptClientFingerprint', 'clientIdDigest'),
                                          ('receiptServerFingerprint', 'serverIdDigest')))
        keys = ("clientIdDigest", "serverIdDigest")
        return any(job.get(k) for k in keys) and all(
            not job.get(k) or job[k] == evidence.get(k) for k in keys
        )
    if basis == "receipt_id":
        expected = {
            value
            for value in (
                _validated_fingerprint(job.get("receiptClientFingerprint")),
                _validated_fingerprint(job.get("receiptServerFingerprint")),
            )
            if value
        }
        return bool(expected and observed.intersection(expected))
    if basis == "unique_post_baseline":
        baseline = _validated_fingerprint(job.get("baselineClientFingerprint"))
        baseline_at = _millis(job.get("baselineCreatedMs"))
        client = evidence.get("clientIdDigest")
        return bool(
            baseline
            and baseline_at is not None
            and client
            and client != baseline
            and created > baseline_at
        )
    return False


def confirm_job_cas(
    claim: ReceiptRecheckClaim,
    evidence: Mapping[str, Any],
    *,
    now: Optional[datetime] = None,
) -> bool:
    """Atomically promote history/state while every captured fact still matches."""
    now = _as_utc(now, default=_utc_now()) or _utc_now()
    expected = claim.job
    minimized = _safe_evidence(evidence)
    if not _evidence_matches_job(expected, minimized):
        return False

    def mutate(account, job):
        if _lease_expired(job, now):
            return False, False
        if str(job.get("loginGenerationDigest") or "") != _login_digest(account):
            return False, False
        if str(job.get("attemptId") or "") != claim.attempt_id:
            return False, False
        configured = _configured_target_for_job(account, job)
        if configured is None:
            return False, False
        target_name, target_ref = configured
        histories = _records_with_attempt(account.get("message_history"), claim.attempt_id)
        states = _records_with_attempt(account.get("target_states"), claim.attempt_id)
        if len(histories) != 1 or len(states) != 1:
            return False, False
        history_key, history = histories[0]
        state_key, state = states[0]
        scratch = deepcopy(account)
        history_ref = streak_state.target_ref_for_stored_key(scratch, history_key)
        native = bool(expected.get("nativeEmoji"))
        native_pending = native and expected.get('historyStatus') == streak_state.STATE_SENT_UNVERIFIED
        if native:
            from core.interactive_emoji import label_for
            label = label_for(history.get("message"))
            required_source = ('native_emoji_pending' if native_pending
                               else 'cdp_message_send_receipt_without_dom_bubble')
            if (not label or history.get("confirmationSource") != required_source
                    or state.get("confirmationSource") != required_source
                    or (not native_pending and not streak_state.receipt_is_strong(history.get('serverReceipt')))
                    or job.get("nativeEmoji") != expected["nativeEmoji"]
                    or _digest("native-emoji", account, label) != expected["nativeEmoji"]
                    or not _evidence_matches_job(job, minimized)):
                return False, False
        source = "native_emoji_history" if native else SOURCE
        if (
            history_ref != target_ref
            or str(state.get("targetRef") or state_key) != target_ref
            or str(history.get("status") or "") != str(expected.get("historyStatus") or "")
            or history.get("status") != (streak_state.STATE_SENT_UNVERIFIED if native_pending else _RECEIPT_HISTORY_STATUS)
            or str(history.get("sentAt") or "") != str(expected.get("sentAt") or "")
            or str(state.get("status") or "") != str(expected.get("stateStatus") or "")
            or str(state.get("sentAt") or "") != str(expected.get("stateSentAt") or "")
            or _manual_reset_present(history)
            or _manual_reset_present(state)
        ):
            return False, False
        confirmed_at = _iso(now)
        # Copy/update preserves original sentAt, message, serverReceipt and any
        # unrelated audit fields byte-for-byte.
        history.update(
            {
                "status": "confirmed",
                "confirmationLevel": "strong",
                "confirmedAt": confirmed_at,
                "confirmationSource": source,
                "needsVerification": False,
            }
        )
        state.update(
            {
                "status": streak_state.STATE_SEND_CONFIRMED,
                "confirmationLevel": "strong",
                "confirmedAt": confirmed_at,
                "confirmationSource": source,
                "needsVerification": False,
                "updatedAt": confirmed_at,
            }
        )
        if native:
            history["confirmationDetail"] = "已在同一会话的历史记录中核对互动表情"
            state["lastEvidenceDetail"] = "native_emoji_history"
        job.update(
            {
                "status": _STATUS_DONE,
                "reason": "confirmed",
                "confirmedAt": confirmed_at,
                "completedAt": confirmed_at,
                "evidence": minimized,
            }
        )
        job.pop("leaseId", None)
        job.pop("leaseUntil", None)
        return True, True

    return _mutate_claim(claim, mutate, now=now) is True


cas_confirm = confirm_job_cas


def receipt_recheck_request_allowed(method: Any, url: Any) -> bool:
    """Strict page-load policy shared by the default worker and tests."""
    normalized_method = str(method or "").upper()
    parsed = urlsplit(str(url or ""))
    path = parsed.path.rstrip("/").lower()
    # Method-independent explicit deny: a disguised GET must not touch these
    # action endpoints either.
    forbidden = (
        "/v1/message/send",
        "mark_read",
        "/aweme/v1/im/consistency/action/report",
        "/action/report",
    )
    if any(fragment in path for fragment in forbidden):
        return False
    if normalized_method in {"GET", "HEAD", "OPTIONS"}:
        return True
    # Exact union of groups.refresh_request_allowed and
    # im_ui.saas_request_allowed.  Keep the tables local so this pure guard does
    # not import the Playwright-bearing collector modules during unit tests.
    endpoint = ((parsed.hostname or "").lower(), parsed.path.rstrip("/"))
    return endpoint in _REFRESH_POST_ALLOWLIST or endpoint in _SAAS_POST_ALLOWLIST


request_allowed = receipt_recheck_request_allowed


# No innerText/textContent/message body access.  The evaluator walks only the
# committed React tree and projects own-message model metadata.  Raw IDs cross
# the Playwright boundary only in this ephemeral return value; Python hashes
# them before matching or persistence.
OWN_MESSAGE_METADATA_EVALUATOR = r"""() => {
  const visible = node => {
    if (!node || !node.isConnected) return false;
    const style = getComputedStyle(node), rect = node.getBoundingClientRect();
    return style.display !== 'none' && style.visibility !== 'hidden'
      && rect.width > 0 && rect.height > 0;
  };
  const panels = Array.from(document.querySelectorAll('#sub-app .componentsRightPanelwrapper'))
    .filter(visible);
  if (panels.length !== 1) return [];
  const nodes = Array.from(panels[0].querySelectorAll('[data-e2e="msg-item-content"]'))
    .filter(visible);
  const rootIndex = new Map();
  const committed = node => {
    const rawKey = Object.keys(node || {}).find(k => k.startsWith('__reactFiber'));
    let raw = rawKey && node[rawKey];
    if (!raw) return null;
    let top = raw, guard = 0;
    while (top.return && guard++ < 200) top = top.return;
    const current = top.stateNode && top.stateNode.current;
    if (!current) return null;
    let index = rootIndex.get(current);
    if (!index) {
      index = new Map();
      const stack = [current];
      while (stack.length && index.size < 30000) {
        const fiber = stack.pop();
        if (!fiber || index.has(fiber.stateNode)) continue;
        if (fiber.stateNode && typeof fiber.stateNode.nodeType === 'number') index.set(fiber.stateNode, fiber);
        if (fiber.sibling) stack.push(fiber.sibling);
        if (fiber.child) stack.push(fiber.child);
      }
      rootIndex.set(current, index);
    }
    return index.get(node) || null;
  };
  const bounded = value => {
    if (typeof value !== 'string' && typeof value !== 'number' && typeof value !== 'bigint')
      return {present: value !== undefined && value !== null, value: null};
    if (typeof value === 'number' && !Number.isSafeInteger(value))
      return {present: true, value: null};
    const text = String(value);
    return {present: true, value: text.length > 0 && text.length <= 128 ? text : null};
  };
  const result = [];
  for (const node of nodes.slice(-200)) {
    if (!node || !node.isConnected) continue;
    let fiber = committed(node), message = null;
    for (let depth = 0; fiber && depth <= 8; depth++, fiber = fiber.return) {
      const candidate = fiber.memoizedProps && fiber.memoizedProps.message;
      if (candidate && typeof candidate === 'object') { message = candidate; break; }
    }
    if (!message || message.isFromMe !== true) continue;
    let createdMs = null;
    if (message.createdAt instanceof Date) createdMs = message.createdAt.getTime();
    else if (typeof message.createdAt === 'number') createdMs = message.createdAt;
    else if (typeof message.createdAt === 'string') {
      const parsed = Date.parse(message.createdAt); if (Number.isFinite(parsed)) createdMs = parsed;
    }
    if (!Number.isFinite(createdMs) || createdMs <= 0) continue;
    const client = bounded(message.clientId);
    // An unlabelled native sticker needs both receipt IDs downstream.
    const images = [...node.querySelectorAll('img')].filter(visible);
    const image = images.length === 1 ? images[0] : null;
    const row = node.closest('.MessageBoxContentcolumnBox');
    const failed = message.isFailed || message.failed ||
      [message.status, message.sendStatus].some(s => /^(fail(ed)?|error|pending|sending)$/i.test(String(s))) ||
      row?.querySelector(
      '[data-e2e="msg-send-failed"],[class*="sendFail"],[class*="SendFail"]');
    // Ignore layout whitespace only. No text leaves the page.
    const hasTextNode = image && document.createTreeWalker(node, NodeFilter.SHOW_TEXT, {
      acceptNode: n => /\S/.test(n.data) ? NodeFilter.FILTER_ACCEPT : NodeFilter.FILTER_SKIP
    }).nextNode();
    const standalone = image && !failed && !hasTextNode &&
      !node.querySelector('.MessageItemTextbubbleTextContent,video,audio,canvas');
    const unlabelledSticker = !!(standalone && node.querySelectorAll('img').length === 1 &&
      node.querySelector('.MessageItemEmojiemojiBox .MessageItemEmojiimage') &&
      image.closest('.MessageItemEmojiimage')?.closest('.MessageItemEmojiemojiBox') &&
      !node.querySelector('[alt],[title],[aria-label]'));
    const label = standalone
      ? (image.getAttribute('alt') || image.getAttribute('title') || image.getAttribute('aria-label') || '').trim()
      : '';
    const emoji = ['续火花', '比心', '在干嘛'].find(name => label === name || label === '[' + name + ']');
    // Generic messageId can be a local placeholder until upload completes.
    const server = bounded(message.serverId ?? message.serverMessageId ?? ((emoji || unlabelledSticker) ? null : message.messageId));
    result.push({
      emoji: emoji || null,
      unlabelledSticker,
      createdMs: Math.trunc(createdMs),
      clientIdPresent: client.present,
      clientId: client.value,
      serverIdPresent: server.present,
      serverId: server.value
    });
  }
  return result.slice(-100);
}"""


def _candidate_fingerprints(
    account: Mapping[str, Any], observation: Mapping[str, Any], prefix: str
) -> set[str]:
    # Production evaluator returns raw ephemeral ids, which are immediately
    # projected. Tests may inject an explicitly named internal digest only.
    direct = _validated_fingerprint(observation.get(prefix + "Digest"))
    result = {direct} if direct else set()
    result.update(_identifier_fingerprints(account, observation.get(prefix)))
    return result


def match_own_message_metadata(
    job: Mapping[str, Any],
    observations: Any,
    *,
    account: Optional[Mapping[str, Any]] = None,
) -> Optional[dict[str, Any]]:
    """Pure metadata matcher; message text is neither accepted nor inspected."""
    account = account or {}
    if not isinstance(observations, (list, tuple)):
        return None
    dispatch_ms = _millis(job.get("dispatchMs"))
    enqueued = _as_utc(job.get("enqueuedAt"))
    if dispatch_ms is None or enqueued is None:
        return None
    if job.get("nativeEmoji"):
        candidates = []
        for raw in observations:
            if not isinstance(raw, Mapping):
                continue
            if raw.get("emoji") is None:
                # _evidence_matches_job must then match both IDs on this one row.
                if (raw.get("unlabelledSticker") is not True
                        or job.get("historyStatus") != _RECEIPT_HISTORY_STATUS
                        or not _validated_fingerprint(job.get("receiptClientFingerprint"))
                        or not _validated_fingerprint(job.get("receiptServerFingerprint"))):
                    continue
            elif _digest("native-emoji", account, raw["emoji"]) != job["nativeEmoji"]:
                continue
            if not valid_native_id(raw.get("serverId")) or raw["serverId"] == raw.get("clientId"):
                continue
            evidence = {
                "matchBasis": "native_emoji", "matchedCreatedMs": raw.get("createdMs"),
                "serverIdDigest": fingerprint_identifier(account, raw["serverId"]),
                "clientIdDigest": fingerprint_identifier(account, raw.get("clientId")),
                "serverIdPresent": True, "clientIdPresent": bool(raw.get("clientId")),
            }
            # The upstream ID hashes and observation hashes use distinct domains.
            for key, field in (('receiptClientFingerprint', 'clientId'), ('receiptServerFingerprint', 'serverId')):
                if job.get(key):
                    value = raw.get(field)
                    evidence[field + 'Digest'] = (_fingerprint_projection(
                        account, hashlib.sha256(value.encode('utf-8')).hexdigest()
                    ) if valid_native_id(value) else None)
            if _evidence_matches_job(job, evidence):
                candidates.append(evidence)
        return candidates[0] if len(candidates) == 1 else None
    lower = dispatch_ms - 5_000
    upper = int(enqueued.timestamp() * 1000) + 5_000
    baseline_created = _millis(job.get("baselineCreatedMs"))
    baseline_fp = _validated_fingerprint(job.get("baselineClientFingerprint"))
    expected = {
        str(job.get("receiptClientFingerprint") or "").lower(),
        str(job.get("receiptServerFingerprint") or "").lower(),
    }
    expected = {value for value in expected if _HEX_DIGEST.fullmatch(value)}
    candidates = []
    for raw in observations:
        if not isinstance(raw, Mapping):
            continue
        created = _millis(raw.get("createdMs"))
        if created is None or not lower <= created <= upper:
            continue
        if baseline_created is not None and created <= baseline_created:
            continue
        client = _candidate_fingerprints(account, raw, "clientId")
        server = _candidate_fingerprints(account, raw, "serverId")
        if baseline_fp and baseline_fp in client:
            continue
        fingerprints = client | server
        if expected and not fingerprints.intersection(expected):
            continue
        candidates.append((created, raw, client, server, fingerprints.intersection(expected)))
    if expected:
        if len(candidates) != 1:
            return None
        basis = "receipt_id"
    else:
        # Without a receipt id, require a complete pre-send client boundary and
        # exactly one later own model with a different nonempty client id.
        if (
            baseline_created is None
            or baseline_fp is None
            or len(candidates) != 1
            or not candidates[0][2]
            or baseline_fp in candidates[0][2]
        ):
            return None
        basis = "unique_post_baseline"
    created, raw, client, server, matched = candidates[0]
    return {
        "matched": True,
        "matchedCreatedMs": created,
        "matchBasis": basis,
        "clientIdPresent": raw.get("clientIdPresent") is True,
        "serverIdPresent": raw.get("serverIdPresent") is True,
        **({"clientIdDigest": sorted(client)[0]} if client else {}),
        **({"serverIdDigest": sorted(server)[0]} if server else {}),
    }


match_metadata = match_own_message_metadata


def _pid_alive(pid: Any) -> bool:
    try:
        number = int(pid)
        if number <= 0:
            return False
        os.kill(number, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except (TypeError, ValueError, OSError):
        return False


def task_run_active(path: Optional[Path] = None) -> bool:
    """Fail closed while the global sender lock is owned by a live process.

    The sender owns ``task.run.lock.guard`` for its whole run.  A stale metadata
    file with a dead pid is not active; every malformed/permission condition is.
    """
    lock_path = Path(path) if path is not None else Path("logs/task.run.lock")
    guard = FileLock(f"{lock_path}.guard", timeout=0)
    acquired = False
    try:
        guard.acquire()
        acquired = True
    except FileLockTimeout:
        return True
    except Exception:
        return True
    finally:
        if acquired:
            guard.release()
    if not lock_path.exists():
        return False
    try:
        metadata = json.loads(lock_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return True
    return _pid_alive(metadata.get("pid"))


def account_send_activity(account: Mapping[str, Any]) -> bool:
    states = account.get("target_states")
    if not isinstance(states, dict):
        return False
    return any(
        isinstance(state, dict)
        and str(state.get("status") or "") == streak_state.STATE_IN_FLIGHT
        for state in states.values()
    )


def _sender_idle(account: Mapping[str, Any]) -> bool:
    if task_run_active():
        return False
    try:
        from utils.config import get_userData

        live = streak_state.find_matching_account(
            get_userData(force_reload=True), dict(account)
        )
    except Exception:
        return False
    return live is not None and not account_send_activity(live)


async def _route_guard(route) -> None:
    request = route.request
    if receipt_recheck_request_allowed(request.method, request.url):
        await route.continue_()
    else:
        await route.abort()


def valid_native_id(value):
    return (isinstance(value, str) and 0 < len(value) <= 128 and value.isprintable()
            and value == value.strip() and value.lower() not in {"0", "-1", "null", "undefined", "nan"})


async def native_snapshot(page):
    """An unreadable page means unknown delivery, never a reason to click twice."""
    try:
        return await _metadata_rows(page)
    except Exception:
        return None


def native_receipt_matches(observation, receipt):
    """Require at least one receipt ID and agreement on every supplied field."""
    if not observation or not streak_state.receipt_is_strong(receipt):
        return False
    matched = False
    for field in ('client', 'server'):
        expected = receipt.get(field + 'MessageFingerprint')
        if expected is None:
            continue
        value = observation.get(field + 'Id')
        if (not valid_native_id(value) or
                hashlib.sha256(value.encode('utf-8')).hexdigest() != _validated_fingerprint(expected)):
            return False
        matched = True
    return matched


def new_native_emoji(before, after, label, dispatch_ms, *, receipt=None):
    """Require one new own sticker, identified by label or a dual-ID receipt."""
    if before is None or not after:
        return None
    old = {row.get(k) for row in before for k in ("clientId", "serverId") if valid_native_id(row.get(k))}
    latest = max((row["createdMs"] for row in before), default=0)
    def matches(row):
        if row.get("emoji") is not None:
            return row["emoji"] == label
        return (row.get("unlabelledSticker") is True and receipt
                and receipt.get("clientMessageFingerprint") and receipt.get("serverMessageFingerprint")
                and native_receipt_matches(row, receipt))

    rows = [row for row in after if row["createdMs"] >= dispatch_ms - 1000
            and row["createdMs"] > latest and matches(row)]
    if len(rows) != 1:
        return None
    row = rows[0]
    ids = {k: row[k] for k in ("clientId", "serverId") if valid_native_id(row.get(k))}
    if (not ids or old.intersection(ids.values()) or len(set(ids.values())) != len(ids)
            or any(row.get(k + 'Present') and k not in ids for k in ('clientId', 'serverId'))):
        return None
    return dict(ids, emoji=label)


async def _metadata_rows(page) -> list[dict[str, Any]]:
    value = await page.evaluate(OWN_MESSAGE_METADATA_EVALUATOR)
    if not isinstance(value, list):
        raise RuntimeError("metadata_unavailable")
    result = []
    for row in value[:100]:
        if not isinstance(row, dict):
            continue
        created = _millis(row.get("createdMs"))
        if created is None:
            continue
        # Keep raw ids only in this local list.  The caller hashes them before
        # returning evidence or touching durable state.
        result.append(
            {
                "createdMs": created,
                "emoji": row.get("emoji"),
                "unlabelledSticker": row.get("unlabelledSticker") is True,
                "clientIdPresent": row.get("clientIdPresent") is True,
                "clientId": row.get("clientId") if isinstance(row.get("clientId"), str) else None,
                "serverIdPresent": row.get("serverIdPresent") is True,
                "serverId": row.get("serverId") if isinstance(row.get("serverId"), str) else None,
            }
        )
    return result


async def _scroll_state(page, element) -> dict[str, Any]:
    value = await page.evaluate(
        """async e => { e.scrollTop += Math.max(1,e.clientHeight); await new Promise(r=>requestAnimationFrame(()=>requestAnimationFrame(r))); return {top:e.scrollTop,client:e.clientHeight,height:e.scrollHeight}; }""",
        element,
    )
    return value if isinstance(value, dict) else {}


async def _select_friend(page, account: dict[str, Any], target_name: str) -> tuple[bool, str]:
    from core import friend_chat_guard, im_ui
    from core.browser import first_scrollable_element

    # Stable uid+secUid is mandatory even if a nickname happens to be unique.
    binding = streak_state.target_uid_binding(account, target_name)
    if not binding.get("uid") or not binding.get("secUid"):
        return False, "friend_binding_missing"
    if await im_ui.is_saas_ui(page):
        if not await im_ui.activate_saas_filter(page, "friend", timeout_ms=5000):
            return False, "friend_filter_unavailable"
        selectors = im_ui.SAAS_SCROLL_SELECTORS
        row_selector = im_ui.SAAS_ROW_SELECTOR
    else:
        tab = page.get_by_role("tab", name="朋友私信", exact=True)
        if await tab.count() != 1:
            return False, "friend_filter_unavailable"
        await tab.click(timeout=3000)
        selectors = ("#sub-app [role=grid]", "#sub-app .ReactVirtualized__Grid", "#sub-app [class*=semi-list] ul")
        row_selector = "#sub-app li.semi-list-item"
    _selector, scroll = await first_scrollable_element(page, list(selectors))
    if scroll is None:
        return False, "friend_list_unavailable"
    await page.evaluate("e => { e.scrollTop=0; }", scroll)
    deadline = asyncio.get_running_loop().time() + 7
    while asyncio.get_running_loop().time() < deadline:
        for row in await page.locator(row_selector).all():
            if not await row.is_visible(timeout=300):
                continue
            selected, _reason = await friend_chat_guard.select_friend(
                page, row, account, target_name
            )
            if not selected:
                continue
            ok, reason = await friend_chat_guard.verify_friend(
                page, account, target_name, arm=False, wait=True
            )
            return ok, reason or ("" if ok else "friend_identity_unavailable")
        state = await _scroll_state(page, scroll)
        if state.get("top", 0) + state.get("client", 0) >= state.get("height", 0) - 1:
            break
    return False, "friend_not_found"


async def _select_group(page, account: dict[str, Any], target_name: str) -> tuple[bool, str]:
    from core import im_ui, saas_group_guard
    from core.browser import first_scrollable_element

    bound = _bound_group_id(account, target_name)
    if not bound:
        return False, "group_binding_missing"
    # The audited bound-id guard is available only on the current SaaS model;
    # legacy-name fallback would weaken this delayed verifier.
    if not await im_ui.is_saas_ui(page):
        return False, "group_bound_guard_unavailable"
    if not await im_ui.activate_saas_filter(page, "group", timeout_ms=5000):
        return False, "group_filter_unavailable"
    _selector, scroll = await first_scrollable_element(
        page, list(im_ui.SAAS_SCROLL_SELECTORS)
    )
    if scroll is None:
        return False, "group_list_unavailable"
    await page.evaluate("e => { e.scrollTop=0; }", scroll)
    deadline = asyncio.get_running_loop().time() + 7
    while asyncio.get_running_loop().time() < deadline:
        for row in await page.locator(im_ui.SAAS_ROW_SELECTOR).all():
            if not await row.is_visible(timeout=300):
                continue
            if await saas_group_guard.read_row_id(row) != bound:
                continue
            if await saas_group_guard.select_row(row, bound) != "clicked":
                return False, "group_identity_unavailable"
            await asyncio.sleep(0.1)
            ok, reason = await saas_group_guard.verify_open(page, None, bound)
            return ok, reason or ("" if ok else "group_identity_unavailable")
        state = await _scroll_state(page, scroll)
        if state.get("top", 0) + state.get("client", 0) >= state.get("height", 0) - 1:
            break
    return False, "group_not_found"


async def _wait_for_inbox(page) -> bool:
    """The outer app can be present long before the inbox is usable."""
    from core import im_ui
    from core.friends import _legacy_friend_ui_present

    if await im_ui.wait_for_saas_ui(
        page, timeout_ms=55_000, legacy_probe=lambda: _legacy_friend_ui_present(page)
    ):
        await page.locator(im_ui.SAAS_ROW_SELECTOR).first.wait_for(state="visible", timeout=15_000)
        return True
    return await _legacy_friend_ui_present(page)


async def _browser_worker_impl(claim: ReceiptRecheckClaim) -> dict[str, Any]:
    from core import im_ui
    from core.browser import (
        account_profile_name,
        acquire_browser_account_lock,
        douyin_network_modes,
        get_persistent_browser_context,
        normalize_persistent_profile_config,
        release_browser_account_lock,
    )
    from core.friends import CHAT_PAGE_URL

    account = claim.account
    # Cleanup quarantine is mandatory for a shared persistent profile. Without
    # capacity admission, an unproven Chromium teardown could race the sender.
    from core.browser_capacity import browser_capacity_enabled

    if not browser_capacity_enabled():
        return {"status": "bypassed", "reason": "capacity_guard_required"}
    if not claim.target_name:
        return {"status": "bypassed", "reason": "target_unresolved"}
    if not _sender_idle(account):
        return {"status": "bypassed", "reason": "send_activity"}

    account_name = str(account.get("username") or account.get("unique_id") or "")
    lock_handle = lock_path = lock_id = None
    playwright = context = page = None
    cleanup_ok = True
    result: dict[str, Any] = {"status": "bypassed", "reason": "worker_error"}
    try:
        try:
            lock_handle, lock_path, lock_id = await acquire_browser_account_lock(
                account, account_name, wait_seconds=0, poll_seconds=0.01
            )
        except Exception:
            return {"status": "bypassed", "reason": "account_busy"}
        if not _sender_idle(account):
            return {"status": "bypassed", "reason": "send_activity"}
        # Close the sender-admission race after owning the account lock. A
        # sender that claimed the global run lock in the preceding gap wins;
        # this check yields the account immediately before browser admission.
        if task_run_active() or account_send_activity(account):
            return {"status": "bypassed", "reason": "send_task_active"}
        mode = douyin_network_modes()[0]
        # Drive the account's existing profile: this verifier must observe the
        # same login/session as the sender, never seed a throwaway context from
        # a copied token or cookie collection.
        from utils.config import get_config

        profile = normalize_persistent_profile_config(get_config(force_reload=True))
        if not profile.get("enabled"):
            return {"status": "bypassed", "reason": "persistent_profile_disabled"}
        if not _sender_idle(account):
            return {"status": "bypassed", "reason": "send_activity"}
        if task_run_active():
            return {"status": "bypassed", "reason": "send_task_active"}
        playwright, context, _profile_dir = await get_persistent_browser_context(
            account_profile_name(account),
            GUI=False,
            root=profile.get("root"),
            network_mode=mode,
            service_workers="block",
            accept_downloads=False,
            # Persistent Chromium can restore old tabs during launch. Start it
            # offline so no restored page/worker can beat the route guards.
            offline=True,
        )
        await context.route("**/*", _route_guard)
        if not hasattr(context, "route_web_socket"):
            return {"status": "bypassed", "reason": "websocket_guard_unavailable"}
        await context.route_web_socket("**/*", im_ui.deny_refresh_socket)
        if not _sender_idle(account):
            return {"status": "bypassed", "reason": "send_activity"}
        # Persistent startup may restore tabs before Playwright can attach its
        # route handlers. Do not trust or reuse any restored document: close all
        # of them after the deny-first handlers are installed, then create the
        # sole guarded page used by this readback.
        for restored in list(context.pages):
            await restored.close()
        if task_run_active():
            return {"status": "bypassed", "reason": "send_task_active"}
        # Only after the HTTP and WebSocket deny guards are live and every
        # restored document is gone may the isolated readback use the network.
        await context.set_offline(False)
        page = await context.new_page()
        await page.goto(CHAT_PAGE_URL, wait_until="commit", timeout=25_000)
        # Selector-only readiness/login check; no page text is read.
        login_markers = page.locator(
            ".login-mask,.login-guide-container,.login-img-code-wrapper,.pc-login-verification-modal"
        )
        if await login_markers.count() and await login_markers.first.is_visible(timeout=300):
            return {"status": "bypassed", "reason": "login_required"}
        ready = await _wait_for_inbox(page)
        if await login_markers.count() and await login_markers.first.is_visible(timeout=300):
            return {"status": "bypassed", "reason": "login_required"}
        if not ready:
            return {"status": "bypassed", "reason": "inbox_unavailable"}
        if not _sender_idle(account):
            return {"status": "bypassed", "reason": "send_activity"}
        if task_run_active():
            return {"status": "bypassed", "reason": "send_task_active"}
        kind = str(claim.job.get("targetKind") or "")
        if kind == "friend":
            selected, reason = await _select_friend(page, account, claim.target_name)
        elif kind == "group":
            selected, reason = await _select_group(page, account, claim.target_name)
        else:
            selected, reason = False, "target_kind_invalid"
        if not selected:
            return {"status": "bypassed", "reason": _safe_reason(reason, "identity_unavailable")}

        deadline = asyncio.get_running_loop().time() + DOM_POLL_BUDGET_SECONDS
        while True:
            if not _sender_idle(account):
                return {"status": "bypassed", "reason": "send_activity"}
            rows = await _metadata_rows(page)
            evidence = match_own_message_metadata(claim.job, rows, account=account)
            # Drop raw ids before the next await or return.
            rows = []
            if evidence:
                if kind == "friend":
                    from core import friend_chat_guard
                    verified, _ = await friend_chat_guard.verify_friend(
                        page, account, claim.target_name, arm=False, wait=False
                    )
                    if not verified:
                        result = {"status": "bypassed", "reason": "friend_identity_unavailable"}
                        break
                result = {"status": "confirmed", "evidence": evidence}
                break
            if asyncio.get_running_loop().time() >= deadline:
                result = {"status": "done", "reason": "no_match"}
                break
            await asyncio.sleep(DOM_POLL_SECONDS)
    except asyncio.TimeoutError:
        result = {"status": "bypassed", "reason": "worker_timeout"}
    except Exception as exc:
        # Only the exception class is used locally for classification; never put
        # browser text/URLs/identifiers into the queue or returned result.
        category = type(exc).__name__.lower()
        result = {
            "status": "bypassed",
            "reason": "navigation_failed" if "timeout" in category else "browser_failed",
        }
    finally:
        for resource, method in (
            (page, "close"),
            (context, "close"),
            (playwright, "stop"),
        ):
            if resource is None:
                continue
            try:
                await asyncio.wait_for(getattr(resource, method)(), timeout=3)
            except BaseException:
                cleanup_ok = False
        if lock_handle is not None:
            # Browser capacity owns dirty-process quarantine.  The shared account
            # admission lock must not remain captured by long-lived cron after a
            # bounded cleanup failure.
            release_browser_account_lock(
                lock_handle, lock_path, lock_id, account_name
            )
        if not cleanup_ok:
            result = {"status": "bypassed", "reason": "cleanup_failed"}
    return result


async def browser_recheck_worker(claim: ReceiptRecheckClaim) -> dict[str, Any]:
    if not await claim.start():
        return {"status": "bypassed", "reason": "lease_lost"}
    try:
        return await asyncio.wait_for(
            _browser_worker_impl(claim), timeout=WORKER_BUDGET_SECONDS
        )
    except asyncio.TimeoutError:
        return {"status": "bypassed", "reason": "worker_timeout"}


class ReceiptRecheckDispatcher:
    """One-tick dispatcher: atomically claim, await one worker, then return."""

    def __init__(
        self,
        users_path: Optional[Path] = None,
        *,
        worker: Optional[
            Callable[[ReceiptRecheckClaim], Awaitable[Mapping[str, Any]]]
        ] = None,
        clock: Optional[Callable[[], datetime]] = None,
        lease_seconds: int = DEFAULT_LEASE_SECONDS,
    ):
        self.users_path = Path(users_path) if users_path is not None else None
        self.worker = worker or browser_recheck_worker
        self.clock = clock or _utc_now
        self.lease_seconds = lease_seconds

    async def tick(self) -> dict[str, Any]:
        now = _as_utc(self.clock(), default=_utc_now()) or _utc_now()
        claim_row = await asyncio.to_thread(
            claim_due_job,
            path=self.users_path,
            now=now,
            lease_seconds=self.lease_seconds,
        )
        if claim_row is None:
            return {"status": "idle"}
        attempt = claim_row.attempt_id
        try:
            outcome = await self.worker(claim_row)
        except BaseException:
            if not claim_row.started and requeue_job(claim_row, now=self.clock()):
                return {"status": "requeued", "attemptId": attempt, "reason": "worker_crash"}
            bypass_job(claim_row, "worker_crash", now=self.clock())
            return {"status": "bypassed", "attemptId": attempt, "reason": "worker_crash"}
        if not isinstance(outcome, Mapping):
            bypass_job(claim_row, "worker_result_invalid", now=self.clock())
            return {"status": "bypassed", "attemptId": attempt, "reason": "worker_result_invalid"}
        status = str(outcome.get("status") or "")
        reason = _safe_reason(outcome.get("reason"), "worker_error")
        if status == "confirmed":
            if confirm_job_cas(claim_row, outcome.get("evidence") or {}, now=self.clock()):
                return {"status": "confirmed", "attemptId": attempt}
            bypass_job(claim_row, "cas_conflict", now=self.clock())
            return {"status": "bypassed", "attemptId": attempt, "reason": "cas_conflict"}
        if status == "done":
            done_job(
                claim_row,
                reason or "no_match",
                now=self.clock(),
                evidence=outcome.get("evidence") if isinstance(outcome.get("evidence"), Mapping) else None,
            )
            return {"status": "done", "attemptId": attempt, "reason": reason or "no_match"}
        # Browser workers never ask for a retry.  A returned requeue request is
        # itself terminal because the worker has crossed its durable start mark.
        bypass_job(claim_row, reason or "worker_bypassed", now=self.clock())
        return {"status": "bypassed", "attemptId": attempt, "reason": reason or "worker_bypassed"}


async def dispatch_once(
    users_path: Optional[Path] = None,
    *,
    worker: Optional[Callable[[ReceiptRecheckClaim], Awaitable[Mapping[str, Any]]]] = None,
    clock: Optional[Callable[[], datetime]] = None,
    lease_seconds: int = DEFAULT_LEASE_SECONDS,
) -> dict[str, Any]:
    return await ReceiptRecheckDispatcher(
        users_path,
        worker=worker,
        clock=clock,
        lease_seconds=lease_seconds,
    ).tick()


__all__ = [
    "QUEUE_KEY",
    "SOURCE",
    "MIN_DELAY_SECONDS",
    "MAX_DELAY_SECONDS",
    "OWN_MESSAGE_METADATA_EVALUATOR",
    "ReceiptRecheckClaim",
    "ReceiptRecheckDispatcher",
    "account_send_activity",
    "browser_recheck_worker",
    "bypass",
    "bypass_job",
    "cas_confirm",
    "claim",
    "claim_due_job",
    "dispatch_once",
    "done",
    "done_job",
    "enqueue",
    "enqueue_on_receipt_only",
    "fingerprint_identifier",
    "lease",
    "mark_worker_started",
    "match_metadata",
    "match_own_message_metadata",
    "receipt_recheck_request_allowed",
    "request_allowed",
    "requeue",
    "requeue_job",
    "target_digest",
    "task_run_active",
]
