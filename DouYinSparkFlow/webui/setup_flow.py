"""Derive setup progress from the current account and personal preferences."""

import hashlib
import json

from core.identity import account_login_generation, account_uid, identity_state
from core.streak_state import LOGIN_FAILURE_CATEGORIES


def setup_binding_revision(account):
    """Identify the binding shown by a wizard tab without including credentials."""
    if not account:
        return ""
    value = [str(account.get("account_ref") or ""), account_login_generation(account), account_uid(account), identity_state(account)]
    return hashlib.sha256(json.dumps(value, ensure_ascii=False).encode("utf-8")).hexdigest()


def setup_state(accounts, preferences, selected_ref=""):
    account = next((item for item in accounts if item.get("account_ref") == selected_ref), None)
    selection_missing = bool(selected_ref and account is None)
    if not selected_ref:
        account = next((item for item in accounts if account_uid(item) and item.get("cookies")), None)
        account = account or next((item for item in accounts if item.get("cookies")), None)
        account = account or next(iter(accounts), None)
    check = (account or {}).get("login_verification") or {}
    health = (account or {}).get("account_health") or {}
    verification = str(check.get("state") or "")
    conflict = bool(account and (identity_state(account) == "conflict" or verification == "identity_conflict"))
    login_failed = bool(account and (account.get("login_required") or account.get("needs_relogin") or verification == "login_required"))
    if account and account.get("patrol_login_failure"):
        login_failed = True
    if health.get("healthy") is False and health.get("category") in LOGIN_FAILURE_CATEGORIES | {"account_identity_mismatch", "identity_conflict", "expired_cookies", "missing_cookies"}:
        login_failed = True
    bound = bool(account and account_uid(account) and account.get("cookies"))
    ready = bound and not conflict and not login_failed
    pending = bool(ready and (verification in {"verifying", "unverified"} or account.get("pending_login_verification")))
    targets = {
        value.strip() for field in ("targets", "group_targets")
        for value in ((account or {}).get(field) or [])
        if isinstance(value, str) and value.strip()
    }
    messages = [value for value in (preferences.get("messages") or []) if isinstance(value, str) and value.strip()]
    has_targets = bool(ready and targets)
    # An empty list is an explicit global-template choice only after the user
    # has saved a plan; it must not make an untouched account setup-ready.
    from core.personal_streak import has_global_message_templates
    from utils.config import get_config
    using_global_messages = bool(not messages and preferences.get("revision"))
    global_messages_ready = using_global_messages and has_global_message_templates(get_config())
    paused_without_template = bool(using_global_messages and not global_messages_ready
                                   and preferences.get("source") == "account" and not preferences.get("enabled"))
    has_messages = bool(messages or global_messages_ready or paused_without_template)
    can_finish = bool(ready and has_targets and has_messages)
    account_enabled = bool(account and account.get("enabled", True))
    if not account:
        reason = "之前选择的账号已移除或权限已变化，请重新选择自己的账号。" if selection_missing else "先添加自己的抖音账号。"
    elif conflict:
        reason = "保存的登录身份与绑定账号不一致，请重新登录原账号。"
    elif login_failed:
        reason = "这个账号需要重新登录，请先更新登录态。"
    elif not bound:
        reason = "这个账号还没有完成可信身份绑定，请先重新登录并核对身份。"
    elif not has_targets:
        reason = "先选择并保存发送目标。"
    elif not has_messages:
        reason = "全局默认消息为空，请先在“设置 → 消息”配置模板，或填写个人发送内容。" if using_global_messages else "先保存自己的发送设置、时间和时区。"
    else:
        reason = ""
    return {
        "setup_account": account, "ready": ready, "has_targets": has_targets,
        "has_messages": has_messages, "using_global_messages": using_global_messages, "can_finish": can_finish,
        "paused_without_template": paused_without_template,
        "login_pending": pending, "login_verification_state": verification,
        "login_reason": str(check.get("reason") or ""), "setup_blocked_reason": reason,
        "account_enabled": account_enabled,
        "automatic_enabled": bool(account_enabled and preferences.get("enabled")),
        "target_count": len(targets), "message_count": len(messages),
        "setup_binding_revision": setup_binding_revision(account),
        "suggested_step": 1 if not ready else (2 if not has_targets else (3 if not has_messages else 4)),
    }


def requested_step(value, state):
    try:
        step = max(1, min(4, int(value)))
    except (ValueError, TypeError):
        step = state["suggested_step"]
    if step > 1 and not state["ready"]:
        return 1
    if step > 2 and not state["has_targets"]:
        return 2
    if step > 3 and not state["has_messages"]:
        return 3
    return step
