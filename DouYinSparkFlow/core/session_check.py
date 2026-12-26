"""Check the active browser once per account, independently of recipient checks."""
import asyncio
from datetime import datetime, timezone
from importlib.util import find_spec

from core import identity, streak_state

if find_spec("core.unified_schedule"):
    from core import unified_schedule
else:
    unified_schedule = None


class SessionError(RuntimeError):
    def __init__(self, category, reason):
        super().__init__(reason)
        self.category = category


async def verify_browser(context, account):
    """Use the existing browser's current session, never an old stored snapshot."""
    expected = identity.account_uid(account)
    if not expected:
        raise SessionError("login_required", "账号尚未绑定平台 UID，请重新登录并核对账号。")
    try:
        scoped = identity.creator_identity_cookies(await context.cookies([identity.USER_TOKEN_URL]))
        result = await asyncio.to_thread(identity.fetch_trusted_identity, scoped, timeout=5)
        actual = result.get("uid")
        if not identity.is_valid_uid(actual):
            raise identity.IdentityUnavailable("未读到平台 UID")
    except Exception as exc:
        raise SessionError("browser_page_unavailable", "暂时无法确认当前登录账号，已停止本次操作，请稍后重试。") from exc
    if actual != expected:
        raise SessionError("account_identity_mismatch", "当前登录与绑定账号不一致，请重新登录。")


# A verified session can resolve a login prompt. Identity conflicts, explicit
# security challenges, cooldowns and send receipts have separate owners.
RECOVERABLE = {"login_required", "browser_login_required", "protocol_login_required",
               "login_verification_pending"}


def has_conflict(row):
    return (any(row.get(k) for k in identity.IDENTITY_MARKER_KEYS)
            or (row.get("login_verification") or {}).get("state") == "identity_conflict"
            or any((row.get(k) or {}).get("category") == "account_identity_mismatch"
                   for k in ("account_failure", "patrol_login_failure", "account_health")))


def current_sender(row, snapshot):
    return (identity.account_uid(row) == identity.account_uid(snapshot)
            and identity.account_login_generation(row) == identity.account_login_generation(snapshot)
            and not has_conflict(row) and not row.get("patrol_login_failure")
            and not row.get("login_required") and not row.get("needs_relogin")
            and (row.get("login_verification") or {}).get("state") not in {"verifying", "login_required"}
            and (row.get("account_failure") or {}).get("category") not in {"browser_dialog_blocked", "identity_verification_required"})


def resolve_login(row, snapshot, checked_at):
    """Called inside the account write lock after a complete verified manual check."""
    if (not identity.account_uid(snapshot) or identity.account_uid(snapshot) != identity.account_uid(row)
            or not identity.same_login_snapshot(row, snapshot) or has_conflict(row)):
        return False
    verification = row.get("login_verification") or {}
    if verification.get("state") == "verifying" or row.get("browser_cleanup_blocked"):
        return False
    ledger = row.get("unified_schedule_state") or {}
    fault = ledger.get("fault") or {}
    generation = identity.account_login_generation(row)
    same_pause = fault.get("kind") == "login" and fault.get("generation") == generation
    if fault.get("kind") == "login" and (not generation or not same_pause or fault.get("category") not in RECOVERABLE):
        return False
    for key in ("login_verification", "login_required", "needs_relogin", "pending_login_verification",
                "account_failure", "account_health", "patrol_login_failure", "unified_schedule_state"):
        if row.get(key) != snapshot.get(key):
            return False
    for key in ("account_failure", "patrol_login_failure", "account_health"):
        previous = row.get(key) or {}
        if previous.get("category") and previous["category"] not in RECOVERABLE:
            return False
    if same_pause:
        ledger.pop("fault", None)
    for key in ("login_required", "needs_relogin", "pending_login_verification",
                "patrol_login_failure", "account_failure"):
        row.pop(key, None)
    if verification.get("state") in {"login_required", "unverified"}:
        row.pop("login_verification", None)
    row["account_health"] = dict(healthy=True, category="", reason="", checkedAt=checked_at, source="patrol")
    return True


def record_check(row, source, category="", at=None):
    row["session_check"] = {"source": source, "category": category,
                            "checkedAt": at or datetime.now(timezone.utc).isoformat(timespec="seconds"),
                            "generation": identity.account_login_generation(row)}
    if category == "identity_verification_required":
        row["login_required"] = True
        row["account_health"] = dict(healthy=False, category=category, source=source,
                                     checkedAt=row["session_check"]["checkedAt"], reason="请手动完成安全验证。")
    if category == "account_identity_mismatch" and not row.get("identity_mismatch"):
        row["identity_mismatch"] = {"kind": "platform_uid", "detectedAt": row["session_check"]["checkedAt"]}


def reviewed_dialog(row):
    """Only a successful manual check after the same account's dialog may be acknowledged."""
    failure = row.get("account_failure") or {}
    check = row.get("session_check") or {}
    patrol = row.get("patrol") or {}
    login = patrol.get("login") or {}
    attempted = streak_state._parse_time(failure.get("lastAttemptAt"), timezone.utc)
    checked = streak_state._parse_time(check.get("checkedAt"), timezone.utc)
    generation = identity.account_login_generation(row)
    if (failure.get("category") != "browser_dialog_blocked" or not attempted or not checked
            or checked <= attempted or not generation or not identity.account_uid(row)
            or check.get("generation") != generation or check.get("source") != "manual"
            or check.get("category") or patrol.get("checkedAt") != check.get("checkedAt")
            or patrol.get("trigger") != "manual" or patrol.get("conclusion") != "ok"
            or not patrol.get("completed") or login.get("identity") != "verified"
            or login.get("ok") is not True or row.get("browser_cleanup_blocked")
            or streak_state.platform_risk_active(row) or not row.get("enabled", True)
            or not current_sender(dict(row, account_failure={}), row)):
        return ""
    return check["checkedAt"]


def acknowledge_dialog(row, checked_at):
    if not checked_at or reviewed_dialog(row) != checked_at:
        return False
    row.pop("account_failure")
    if (row.get("account_health") or {}).get("category") == "browser_dialog_blocked":
        row.pop("account_health")
    return True


def session_view(row):
    from core.tasks import _schedule_timezone
    now = datetime.now(_schedule_timezone())
    last = row.get("session_check") or {}
    if last.get("generation") != identity.account_login_generation(row):
        last = {}
    checked = streak_state._parse_time(last.get("checkedAt"), timezone.utc)
    source = {"send": "发送时", "manual": "手动检查", "refresh": "刷新好友", "login": "登录验证"}.get(last.get("source"), "")
    health = streak_state.preflight_account(row, now)
    failure = (row.get("account_failure") or {}).get("category")
    check = (row.get("login_verification") or {}).get("state")
    block = None
    if row.get("unified_schedule_state") and unified_schedule is not None:
        if unified_schedule.enabled():
            block = unified_schedule._account_block(row, now.date(), now)
    category = last.get("category")
    issue = (row.get("login_verification") or {}).get("category")
    # A patrol's login verdict is history. Its live block, if any, is already
    # included in preflight_account. Independent target findings remain visible.
    targets = any(item.get("status") in {"missing", "unbound"}
                  for item in (row.get("patrol") or {}).get("targets") or [])
    hint, action, tone = "", "", "warning"
    if (has_conflict(row) or check == "identity_conflict" or category == "account_identity_mismatch"
            or health.get("category") == "account_identity_mismatch"):
        label, tone, action = "身份冲突", "danger", "login"
        hint = "请确认登录的是原抖音账号。身份不一致时会暂停发送。"
    elif not row.get("enabled", True):
        label, tone = "已停用", ""
    elif block == "platform_risk" or health.get("category") == "platform_risk_8610":
        label, tone, hint = "风控暂停", "danger", "自动发送已暂停至次日 0 点，可在首页手动单发。"
    elif (block == "review" or row.get("browser_cleanup_blocked")
          or {failure, issue, category, health.get("category")} & {
              "browser_cleanup_blocked", "browser_dialog_blocked", "identity_verification_required"}):
        label, tone = "待人工核查", "danger"
        hint = "请先处理浏览器弹窗或安全验证，再到账号巡查中核对。"
    elif (block == "login" or check == "login_required" or category in streak_state.LOGIN_FAILURE_CATEGORIES
          or health.get("category") in (RECOVERABLE - {"login_verification_pending"}) | {"expired_cookies", "missing_cookies"}):
        label, tone, action = "登录失效", "danger", "login"
        hint = "请重新登录原账号，保存后会自动验证。"
    elif block in {"paused", "cooldown"} or not health["healthy"]:
        label, hint = "发送暂缓", "请查看发送记录中的暂停原因。"
    elif check == "verifying":
        label, tone = "登录态验证中", "info"
        hint = "登录已保存，浏览器空闲后会自动验证，无需重复登录。"
    elif not identity.account_uid(row):
        label, action = "身份待绑定", "login"
        hint = "请重新登录并核对账号身份。"
    elif check == "unverified":
        label, action = "登录待验证", "retry"
        hint = {
            "browser_resource_unavailable": "浏览器暂不可用，登录已保存。请稍后重试验证。",
            "busy": "浏览器忙，登录已保存。请稍后重试验证。",
            "network_unavailable": "网络异常，登录已保存。请稍后重试验证。",
            "identity_unverified": "暂时无法核对账号身份，请稍后重试验证。",
        }.get(issue, "登录已保存，暂时无法验证。请稍后重试。")
    elif targets or category == "problems":
        label, hint = "目标需要核对", "请在目标好友与群中核对未找到或未绑定的对象。"
    elif category:
        label = {"refresh": "好友刷新未完成", "manual": "巡查未完成", "send": "发送待核对"}.get(
            last.get("source"), "登录待验证")
        hint = "请查看最近一次检查的详情。"
    elif not checked:
        label = "待检查"
    else:
        label, tone = "正常", "success"
    return {"label": label, "source": source, "ok": label == "正常", "tone": tone,
            "hint": hint, "retry": action == "retry", "relogin": action == "login",
            "target_issue": targets and label != "目标需要核对",
            "when": checked.astimezone(now.tzinfo).strftime("%m-%d %H:%M") if checked else ""}
