"""Emit minimized browser-send observation records to the existing app logger.

An operator-provisioned 32-byte key enables telemetry on the deployed server.
No production state is changed. Inputs such as message text or raw receipts
are assessed in memory only and must never be added to the logged schema.
"""
import hashlib
import hmac
import json
import os
from pathlib import Path
from datetime import date, datetime, timezone

KEY_FILE = Path('/run/storage-key/send-telemetry.key')
PREFIX = "Send attempt telemetry v1 "
_WINDOW_SECONDS = (300, 900, 3600)


def _time(value):
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def timing_features(user, target_ref, observed_at):
    """Bounded counts and ages only; no message, target or receipt values."""
    now = observed_at.astimezone(timezone.utc)
    history = user.get("message_history") or user.get("target_states") or user.get("targetStates") or {}
    failures = user.get("failure_queue") or user.get("recovery_queue") or {}
    target_times = []
    account_times = []
    rejection_times = []
    for mapping, rejection in ((history, False), (failures, True)):
        for ref, entry in mapping.items():
            if not isinstance(entry, dict):
                continue
            value = (entry.get("lastAttemptAt") or entry.get("attemptedAt") or entry.get("sentAt")
                     or entry.get("confirmedAt") or entry.get("attempted_at") or entry.get("sent_at"))
            parsed = _time(value)
            if parsed is None or parsed > now:
                continue
            account_times.append(parsed)
            if str(ref) == str(target_ref):
                target_times.append(parsed)
            if rejection and (entry.get("category") == "send_rejected" or entry.get("kind") == "refusal"):
                rejection_times.append(parsed)
    features = {
        "seconds_since_account_event": min((int((now - v).total_seconds()) for v in account_times), default=None),
        "seconds_since_target_event": min((int((now - v).total_seconds()) for v in target_times), default=None),
    }
    for window in _WINDOW_SECONDS:
        features[f"account_events_{window}s"] = sum((now - item).total_seconds() <= window for item in account_times)
        features[f"rejections_{window}s"] = sum((now - item).total_seconds() <= window for item in rejection_times)
    return features


def open_key():
    try:
        with KEY_FILE.open("rb") as f:
            value = f.read(33)
        return value if len(value) == 32 else None
    except OSError:
        return None


def alias(key, value):
    return hmac.new(key, str(value).encode("utf-8"), hashlib.sha256).hexdigest()[:24]


def holiday_active(config):
    from core.msg_builder import _is_holiday_mode_enabled
    return _is_holiday_mode_enabled(config or {}, date.today())


def template_slot(config, message, holiday_active=False):
    # Exact literal matches only; dynamic/holiday variants cannot be inferred
    # from the rendered result without changing message generation.
    config = config or {}
    if holiday_active or not message:
        return None
    strategy = config.get("sendStrategy") or {}
    items = [str(x).strip() for x in (strategy.get("messageVariants") or []) if str(x).strip()]
    if not items:
        items = [str(config.get("messageTemplate", "续火花")).strip()]
    if not config.get("literalMessageTemplates") and any("[API]" in x for x in items):
        return None  # a rendered dynamic candidate could equal a literal
    matches = [i for i, v in enumerate(items, 1) if v == message]
    return matches[0] if len(matches) == 1 else None


def trigger(user, allow_retry, mode, recovery_kind):
    if allow_retry is True:
        return "manual_single"
    if user.get("_automatic_recovery"):
        return "scheduled_refusal" if recovery_kind == "refusal" else "scheduled_due" if recovery_kind == "unsent" else "scheduled_unknown"
    if mode in {"manual", "manual_unsent_only", "manual_failed_only"}:
        return mode
    return "scheduled_personal" if os.getenv("SPARKFLOW_PERSONAL_USER_ID") else "scheduled_other"


def publish(logger, key, *, user, target_ref, session_token, sequence, kind, trigger_mode,
            route, slot, enter_attempted, summary, receipt_strong, rejected_8610,
            echo, error_category, observed_at, payload_kind='text', message_length=None,
            preflight=None, postcheck=None, response_ms=None):
    if key is None:
        return
    if type(sequence) is not int or trigger_mode not in {
            'manual_single', 'manual', 'manual_unsent_only', 'manual_failed_only',
            'scheduled_refusal', 'scheduled_due', 'scheduled_unknown', 'scheduled_personal', 'scheduled_other'}:
        return
    summary = summary if isinstance(summary, dict) else {}
    receipt = summary.get("send_receipt") or {}
    post = summary.get("send_request_seen") is True
    response = summary.get("send_response_seen") is True
    echo = echo if type(echo) is bool else None
    rejected = rejected_8610 is True and post and response
    accepted = receipt_strong is True and post and response
    if rejected:
        outcome = "rejected_8610"
    elif accepted:
        outcome = "accepted_echo" if echo is True else "accepted_receipt_only" if echo is False else "accepted_echo_unknown"
    elif echo is True and not (post and response and receipt.get("ok") is False):
        outcome = "echo_only"
    elif not enter_attempted and not post and not response:
        outcome = "before_send"
    else:
        outcome = "unverified"
    status = receipt.get("httpStatus")
    account_id = str(user.get("account_ref") or user.get("unique_id") or "")
    if not account_id or not target_ref:
        return
    record = {
        "account": alias(key, "account:" + account_id),
        "target": alias(key, "target:" + account_id + ":" + str(target_ref)),
        "session": alias(key, "session:" + str(session_token)),
        "sequence": sequence,
        "started_at": observed_at.isoformat(timespec="milliseconds"),
        "conversation": "group" if kind == "group" else "friend",
        "mode": trigger_mode,
        "route": route if route in {"direct", "mihomo", "proxy"} else "other",
        "template_id": slot if type(slot) is int and 1 <= slot <= 100000 else None,
        "enter_attempted": bool(enter_attempted),
        "observer_enabled": summary.get("enabled") if type(summary.get("enabled")) is bool else None,
        "post_observed": post if summary else None,
        "response_observed": response if summary else None,
        "http_status": status if type(status) is int and 100 <= status <= 599 else None,
        "echo": echo,
        "outcome": outcome,
        "category": error_category if error_category in {"send_rejected", "browser_stage_timeout", "browser_resource_unavailable", "friend_identity_unavailable", "friend_identity_mismatch", "group_identity_unavailable", "identity_security_unavailable", "identity_verification_required", "login_required", "browser_timeout", "interactive_emoji_unavailable", "unknown"} else None,
    }
    if payload_kind == 'interactive_emoji':
        record['payload_kind'] = 'interactive_emoji'
    elif type(message_length) is int and 0 <= message_length <= 10000:
        record['message_length'] = message_length
    for name, value in timing_features(user, target_ref, observed_at).items():
        if type(value) is int:
            record[name] = value
    if type(response_ms) is int and 0 <= response_ms <= 300000:
        record['response_ms'] = response_ms
    projection = summary.get("send_request_projection")
    if isinstance(projection, dict):
        record["request_schema_known"] = projection.get("known") is True
        for name, value in (
                ("request_source", projection.get("source")),
                ("request_bytes", projection.get("requestBytes")),
                ("request_hmac", projection.get("requestHmac")),
                ("request_cmd", projection.get("cmd")),
                ("request_inbox_type", projection.get("inboxType")),
                ("request_auth_type", projection.get("authType")),
                ("request_sdk_version", projection.get("sdkVersion")),
                ("request_build_number", projection.get("buildNumber")),
                ("request_device_platform", projection.get("devicePlatform")),
                ("request_message_type", projection.get("messageType")),
                ("request_conversation_type", projection.get("conversationType")),
                ("request_ticket_bytes", projection.get("ticketBytes")),
                ("request_ticket_hmac", projection.get("ticketHmac")),
                ("request_conversation_hmac", projection.get("conversationIdHmac")),
                ("request_conversation_short_hmac", projection.get("conversationShortIdHmac")),
                ("request_content_hmac", (projection.get("content") or {}).get("hmac")),
                ("request_content_bytes", (projection.get("content") or {}).get("bytes")),
                ("request_content_text_bytes", (projection.get("content") or {}).get("textBytes")),
                ("request_content_awe_type", (projection.get("content") or {}).get("aweType")),
        ):
            if isinstance(value, (str, int)) and not isinstance(value, bool):
                record[name] = value
        for name in ("tokenPresent", "deviceIdPresent", "ticketPresent"):
            value = projection.get(name)
            if type(value) is bool:
                record["request_" + name.replace("Present", "_present").lower()] = value
        for name in ("outerFields", "bodyFields", "sendFields", "extKeys", "clientExtKeys"):
            value = projection.get(name)
            if isinstance(value, list):
                record["request_" + name] = list(value[:64])
        headers = projection.get("headers") or {}
        flags = headers.get("flags") or {}
        for name, value in flags.items():
            if type(value) is bool:
                record["request_header_" + name] = value
    for prefix, values in (("pre", preflight), ("post", postcheck)):
        if not isinstance(values, dict):
            continue
        for name in (
                'friend_binding_complete', 'conversation_verified', 'login_prompt_absent',
                'ui_restriction', 'ui_verification', 'history_response_observed',
                'page_echo_after_rejection', 'ws_inbound_after_rejection', 'readback_conflict'):
            value = values.get(name)
            if type(value) is bool:
                record[prefix + '_' + name] = value
        for name in ('history_response_delta', 'ws_inbound_delta', 'ws_outbound_delta'):
            value = values.get(name)
            if type(value) is int and 0 <= value <= 100000:
                record[prefix + '_' + name] = value
    logger.info("%s%s", PREFIX, json.dumps(record, sort_keys=True, separators=(",", ":")))
