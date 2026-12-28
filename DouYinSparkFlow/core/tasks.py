import asyncio
import base64
import errno
import hashlib
import json
import logging
import os
import random
import re
import unicodedata
import time
from core import send_diagnostics
from core import session_check
from core import action_report_gate
import uuid
from contextlib import contextmanager
from functools import wraps
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from filelock import FileLock, Timeout as FileLockTimeout

from playwright.async_api import Error as PlaywrightError

from core.browser import (
    account_profile_name,
    acquire_browser_account_lock,
    douyin_network_modes,
    first_scrollable_element,
    get_browser,
    get_persistent_browser_context,
    normalize_persistent_profile_config,
    release_browser_account_lock,
    select_douyin_network_mode,
)
from core.browser_resources import BrowserResourceUnavailable, ensure_browser_resources
from core.browser_capacity import BrowserCapacityUnavailable
from core.im_receipt import parse_send_response
from core.im_request import parse_send_request, request_bytes
from core.msg_builder import build_message, build_message_candidates, using_message_config, current_message_config
from core import personal_streak, send_pause
from core.identity import same_login_snapshot
from core.protocol_dispatch import run_protocol_tasks
from core.profile_cookies import prepare_profile_cookies, publish_profile_cookies
from core import friend_identity, friend_chat_guard, notifications, streak_state, im_ui, saas_group_guard
from core import identity_security, interactive_emoji, saas_editor, send_attempt_telemetry, send_run_telemetry
from core.send_state import parse_sent_at, target_is_strong_confirmed_today
from utils.config import (
    get_config,
    get_userData,
    normalize_unique_id,
    update_user_data,
)
from utils.logger import setup_logger


logger = setup_logger(level=logging.DEBUG)
_ACTIVE_RUN_ID = ""
debug_artifacts_dir = Path("logs/debug_artifacts")
debug_artifacts_dir.mkdir(parents=True, exist_ok=True)
CREATOR_HOME_URL = "https://creator.douyin.com/"
CREATOR_CHAT_URL = "https://creator.douyin.com/creator-micro/data/following/chat"

BROWSER_STAGE_TIMEOUT_SECONDS = 30
BROWSER_LOGIN_CHECK_TIMEOUT_SECONDS = 90
# How long the sender waits for the IM SaaS micro-frontend to mount before it
# rejects the page as unrecognized. Slow hydration regularly exceeds the old
# 30s probe and was misreported as an account-level failure.
SENDER_SAAS_DETECT_TIMEOUT_MS = 60000
BROWSER_CLEANUP_TIMEOUT_SECONDS = 5
# Keep strong references to fail-closed locks: FileLock.__del__ releases them.
_BLOCKED_BROWSER_LOCKS = {}
# Track ownership across nested stage tasks. Uncooperative work stays strongly
# referenced and keeps its account blocked; never close a Task's raw coroutine.
from contextvars import ContextVar
_BROWSER_OPERATION_OWNER = ContextVar('browser_operation_owner', default=None)
_PERSONAL_BATCH_PROGRESS = ContextVar('personal_batch_progress', default=None)


def _note_personal_batch(*, blocked=False, attempted=False):
    progress = _PERSONAL_BATCH_PROGRESS.get()
    if progress is not None:
        progress['blocked'] |= blocked
        progress['attempted'] |= attempted


def _personal_batch_status():
    progress = _PERSONAL_BATCH_PROGRESS.get()
    if progress is not None and progress['blocked']:
        return 'personal_batch_partial' if progress['attempted'] else 'deferred_personal_pre_send'
    return None
_PENDING_BROWSER_TASKS = set()
_CURRENT_BROWSER_OPERATION_OWNER = object()


class BrowserStageTimeout(RuntimeError):
    category = "browser_stage_timeout"

    def __init__(self, stage):
        self.stage = stage
        super().__init__(f"browser_stage_timeout stage={stage}")


def _consume_browser_task(task):
    if not task.cancelled():
        task.exception()


def _track_browser_operation(task, *, owner=_CURRENT_BROWSER_OPERATION_OWNER):
    """Keep every browser reader owned until it really acknowledges exit."""
    if owner is _CURRENT_BROWSER_OPERATION_OWNER:
        owner = _BROWSER_OPERATION_OWNER.get()
    if owner is not None:
        owner.add(task)
    _PENDING_BROWSER_TASKS.add(task)
    def completed(done):
        if owner is not None:
            owner.discard(done)
        _PENDING_BROWSER_TASKS.discard(done)
        _consume_browser_task(done)
    task.add_done_callback(completed)
    return task


async def _cancel_browser_operation(task, grace):
    # Cancellation is cooperative. Keep ownership if two bounded cancellation
    # attempts cannot stop it; forcibly closing its coroutine is not safe.
    for _ in range(2):
        if task.done():
            return True
        task.cancel()
        done, _ = await asyncio.wait({task}, timeout=grace)
        if done:
            return True
    return False


async def _run_browser_stage(stage, operation, *, timeout_seconds=None,
                             cancel_grace_seconds=.5):
    """Bound the entire operation, including its broad inner exception catches.

    asyncio.wait_for alone waits indefinitely for cancellation acknowledgement.
    Logs deliberately contain only a static stage name and elapsed time.
    """
    default_timeout = (BROWSER_LOGIN_CHECK_TIMEOUT_SECONDS if stage == "login_check"
                       else BROWSER_STAGE_TIMEOUT_SECONDS)
    timeout = default_timeout if timeout_seconds is None else timeout_seconds
    loop = asyncio.get_running_loop()
    started = loop.time()
    logger.info("Browser stage begin stage=%s", stage)
    resource_before = None
    resource_stage = stage in {"whole_account", "dismiss_dialogs", "navigation", "confirm_message", "input_before_type", "input_after_type", "read_observer"}
    if resource_stage:
        try:
            resource_before = send_diagnostics.cached_local_resources()
        except Exception:
            pass  # Diagnostic availability cannot change a browser operation.
    owner = _BROWSER_OPERATION_OWNER.get()
    owner_token = None
    if owner is None:
        owner = set()
        owner_token = _BROWSER_OPERATION_OWNER.set(owner)
    task = _track_browser_operation(asyncio.ensure_future(operation))
    outcome = "error"
    try:
        done, _ = await asyncio.wait({task}, timeout=timeout)
        if not done:
            outcome = "timeout"
            await _cancel_browser_operation(task, cancel_grace_seconds)
            raise BrowserStageTimeout(stage)
        result = task.result()
        outcome = "ok"
        return result
    except asyncio.CancelledError:
        outcome = "cancelled"
        await _cancel_browser_operation(task, cancel_grace_seconds)
        raise
    finally:
        if not task.done():
            task.cancel()
        if owner_token is not None:
            _BROWSER_OPERATION_OWNER.reset(owner_token)
        logger.info("Browser stage end stage=%s outcome=%s duration=%.3fs",
                    stage, outcome, loop.time() - started)
        if resource_stage and (outcome != "ok" or stage == "whole_account"):
            try:
                resource_after = send_diagnostics.cached_local_resources()
                if resource_after is None:
                    metrics = {'diagnostic_only': True, 'unavailable': True}
                else:
                    metrics = send_diagnostics.resource_interval(resource_before or resource_after, resource_after)
                    metrics['interval_start_available'] = resource_before is not None
                    metrics['sample_age_seconds'] = round(max(0, time.monotonic()-resource_after['monotonic']),3)
                logger.warning("Browser stage resources stage=%s outcome=%s metrics=%s", stage, outcome,
                               json.dumps(metrics, sort_keys=True))
            except Exception:
                pass  # Never replace the original result/exception during cleanup.


def _bounded_browser_stage(stage, *, cancel_grace_seconds=.1):
    def decorate(function):
        @wraps(function)
        async def bounded(*args, **kwargs):
            return await _run_browser_stage(stage, function(*args, **kwargs),
                                            cancel_grace_seconds=cancel_grace_seconds)
        return bounded
    return decorate


async def _bounded_target_scan(generator, timeout_seconds, *, stop=None):
    # A fresh deadline for each __anext__: time spent delivering a yielded
    # target is explicitly outside the scan-next budget.
    while stop is None or not stop():
        try:
            target = await _run_browser_stage(
                "scan_next_target", generator.__anext__(), timeout_seconds=timeout_seconds)
        except StopAsyncIteration:
            return
        yield target


async def _run_friend_scan_stage(stage, operation, *, scan_started_at, max_scan_seconds):
    """Bound one DOM scan phase without extending the configured scan budget."""
    remaining = max_scan_seconds - (asyncio.get_running_loop().time() - scan_started_at)
    # A phase that starts at the deadline still gets a bounded cancellation path
    # and reports its concrete phase rather than waiting for the outer scan.
    timeout = min(BROWSER_STAGE_TIMEOUT_SECONDS, max(.001, remaining))
    return await _run_browser_stage(stage, operation, timeout_seconds=timeout)


async def _navigate_with_retries(name, operation, **kwargs):
    return await _run_browser_stage(
        "navigation", retry_operation(name, operation, **kwargs), timeout_seconds=180)


# Route reuse is deliberately narrower than ordinary navigation recovery: a
# persistent profile may be reopened only before the first committed navigation.
_PRE_DISPATCH_NETWORK_ERRORS = frozenset({
    "net::err_connection_refused",
    "net::err_connection_reset",
    "net::err_connection_closed",
    "net::err_connection_aborted",
    "net::err_connection_timed_out",
    "net::err_address_unreachable",
    "net::err_name_not_resolved",
    "net::err_internet_disconnected",
    "net::err_proxy_connection_failed",
})
_PRE_DISPATCH_RISK_MARKERS = (
    "login_required", "login", "登录", "验证码", "验证", "captcha", "challenge", "8610",
)


class _PreDispatchNetworkRouteFallback(RuntimeError):
    """Signal a single safe profile reopen before any target dispatch exists."""


def _is_pre_dispatch_network_failure(page, exc, navigation_state=None):
    """Require positive evidence that the first home navigation never committed."""
    if (not navigation_state or not navigation_state.get("tracking")
            or navigation_state.get("committed") or navigation_state.get("completed")):
        return False
    if not isinstance(exc, PlaywrightError):
        return False
    detail = str(exc or "")
    lowered = detail.lower()
    if any(marker in lowered for marker in _PRE_DISPATCH_RISK_MARKERS):
        return False
    if re.search(r"\bhttp\s*[45]\d\d\b", lowered):
        return False
    if not any(code in lowered for code in _PRE_DISPATCH_NETWORK_ERRORS):
        return False
    try:
        page_url = str(page.url or "").strip()
    except Exception:
        return False
    return page_url in {"", "about:blank"}


def _route_reopen_cleanup_proven(session_state, operation_tasks):
    """Persistent profile reuse is forbidden until the old context is provably gone."""
    return (
        session_state.get("cleanup_complete") is True
        and not session_state.get("launch_pending")
        and not any(not task.done() for task in operation_tasks)
    )


async def _cleanup_browser_session(page, context, playwright, state, *, browser=None):
    context_closed = context is None
    cancelled = False
    for stage, resource, method in (
        ("close_page", page, "close"),
        ("close_context", context, "close"),
        ("close_browser", browser, "close"),
        ("stop_playwright", playwright, "stop"),
    ):
        if resource is None:
            continue
        try:
            await _run_browser_stage(stage, getattr(resource, method)(),
                                     timeout_seconds=BROWSER_CLEANUP_TIMEOUT_SECONDS)
            if stage == "close_context":
                context_closed = True
        except asyncio.CancelledError:
            # Cancellation during page.close must not skip context/driver close.
            cancelled = True
        except Exception:
            logger.warning("Browser cleanup incomplete stage=%s", stage)
    # stop() is attempted even after close() fails, but is not by itself proof
    # that a persistent Chromium profile has exited. Fail closed in that case.
    state["cleanup_complete"] = context_closed and not state.get("launch_pending")
    if cancelled:
        raise asyncio.CancelledError


def _browser_not_started_targets(user, targets):
    now = datetime.now(_schedule_timezone())
    return [target for target in targets
            if not _target_sent_today(user, target, now)
            and not streak_state.attempt_in_progress(user, target, now)
            and not streak_state.is_sent_unverified(user, target, now)]


def _record_browser_stage_failure(user, exc, targets):
    _persist_account_send_failure(
        user, exc.category, str(exc), datetime.now(timezone.utc).isoformat(timespec="seconds"),
        _browser_not_started_targets(user, targets))


def _automatic_refusal_retry_eligible(user, target, now, schedule_timezone=None):
    """Cooled 8101 retries run only in the configured final fallback job.

    Explicit operator retries retain their separate allow_retry authorization.
    Protocol browser fallback is not the end-of-day fallback signal.
    """
    from core import refusal_retry
    return _is_fallback_run() and refusal_retry.eligible(
        user, target, now, schedule_timezone=schedule_timezone,
    )


def _sender_scope_timezone(user):
    """Validate scope without treating legacy global policy as a profile."""
    scope = user.get("_personal_scope")
    if not isinstance(scope, dict):
        return True, None
    if scope.get('legacy_global_schedule') or scope.get('admin_global_schedule'):
        return personal_streak.authorized(user), None
    schedule_timezone = personal_streak.authorized_schedule_timezone(user)
    return schedule_timezone is not None, schedule_timezone


def _is_global_recovery_context():
    """True only for the global automatic path owned by recovery_queue."""
    if os.getenv('SPARKFLOW_PERSONAL_USER_ID'):
        return False
    from core import recovery_queue
    if not recovery_queue.enabled():
        return False
    if (os.getenv('SPARKFLOW_RECOVERY_PASS') == '1'
            or os.getenv('SPARKFLOW_RECONCILE_ONLY') == '1'):
        return True
    return not _is_manual_run()


def _browser_prelaunch_targets(user, targets, allow_retry, *, scope_user=None):
    from core import refusal_retry, unified_schedule
    source = user if scope_user is None else scope_user
    platform_risk_paused = streak_state.platform_risk_active(user)
    refusal_8101_paused = streak_state.refusal_8101_active(user)
    if platform_risk_paused or (
            refusal_8101_paused
            and not (allow_retry or streak_state.manual_risk_retry_active())):
        return []
    if source.get(unified_schedule.TICKET):
        eligible = [target for target in targets if unified_schedule.permitted(source, target)]
        return unified_schedule.admit_launch(source, eligible)
    now = datetime.now(_schedule_timezone())
    # The fresh ledger row does not carry the original authorization scope.
    scope_ok, schedule_timezone = _sender_scope_timezone(
        user if scope_user is None else scope_user
    )
    if not scope_ok:
        return []
    bulk = _manual_bulk_mode()
    if bulk:
        if not _browser_login_generation_current(source):
            return []
        return [target for target in targets if manual_send_bucket(user, target, now) == bulk]
    from core import recovery_queue, automatic_recovery
    if recovery_queue.enabled() and not unified_schedule.enabled():
        ticket = source.get(automatic_recovery.TICKET) or {}
        if not recovery_queue.allowed_now(now, day=ticket.get('day')):
            return []
        if ticket:
            return [target for target in targets
                    if automatic_recovery.permitted(user, target, now, source=source)]
    if allow_retry:
        # Preserve the existing explicit manual override for sent-unverified;
        # active attempts and confirmed sends still cannot be overridden.
        return [target for target in targets
                if not _target_sent_today(user, target, now)
                and not streak_state.attempt_in_progress(user, target, now)]
    candidates = _browser_not_started_targets(user, targets)
    return [target for target in candidates
            if not refusal_retry.used_today(
                user, target, now, schedule_timezone=schedule_timezone,
            )
            and (not _target_has_non_retryable_failure_today(user, target, now)
                 or _automatic_refusal_retry_eligible(
                     user, target, now, schedule_timezone=schedule_timezone,
                 ))]


async def _require_friend_chat(page, user, target_name, *, arm=False, wait=False):
    if not friend_chat_guard.guard_enabled():
        return
    try:
        latest = _find_matching_account(get_userData(force_reload=True), user)
    except Exception as exc:
        raise friend_chat_guard.FriendIdentityError('friend_identity_unavailable: configuration unreadable') from exc
    if latest is None:
        raise friend_chat_guard.FriendIdentityError('friend_identity_unavailable: target configuration changed')
    configured = latest.get("targets") or []
    if not any(target_match_key(name) == target_match_key(target_name) for name in configured):
        raise friend_chat_guard.FriendIdentityError('friend_identity_unavailable: target configuration changed')
    try:
        ok, reason = await _run_browser_stage("friend_identity", friend_chat_guard.verify_friend(
            page, latest, target_name, arm=arm, wait=wait))
    except (BrowserStageTimeout, BrowserResourceUnavailable, friend_chat_guard.FriendIdentityError):
        raise
    except Exception as exc:
        raise friend_chat_guard.FriendIdentityError('friend_identity_unavailable: verification failed') from exc
    if not ok:
        raise friend_chat_guard.FriendIdentityError('friend_identity_unavailable: ' + reason)


async def retry_operation(name, operation, retries=3, delay=2, *args, **kwargs):
    for attempt in range(retries):
        try:
            return await operation(*args, **kwargs)
        except Exception as exc:
            if attempt < retries - 1:
                logger.warning("%s failed, retry %s/%s: %s", name, attempt + 1, retries, exc)
                await asyncio.sleep(delay)
            else:
                logger.error("%s failed after %s attempts: %s", name, retries, exc)
                raise


from core.task_normalization import (
    _coerce_non_negative_int,
    _coerce_positive_float,
    _coerce_positive_int,
    _normalize_friend_list_scan_config,
    _normalize_send_strategy,
    _normalize_target_name,
    _safe_name,
)  # noqa: F401


def _current_run_mode():
    if _manual_run_unsent_only():
        return "manual_unsent_only"
    if _manual_run_failed_only():
        return "manual_failed_only"
    return "manual" if _is_manual_run() else "scheduled"


def _ordered_targets_for_run(targets, send_strategy):
    ordered = list(targets or [])
    if send_strategy.get("shuffleTargets", True):
        random.shuffle(ordered)
    return ordered


# The sender and the friend refresher must resolve the same profile directory for
# an account, so both helpers live in core.browser and keep their old names here.
_normalize_persistent_profile_config = normalize_persistent_profile_config
_account_profile_name = account_profile_name


def _random_delay_seconds(send_strategy, min_key, max_key):
    return random.randint(send_strategy[min_key], send_strategy[max_key])


async def _sleep_with_log(seconds, reason, account_name):
    if seconds <= 0:
        return
    logger.info("%s for %s by %ss", reason, account_name, seconds)
    await asyncio.sleep(seconds)


LOGIN_REQUIRED_TEXTS = (
    "扫码登录",
    "验证码登录",
    "密码登录",
    "登录/注册",
    "登录后免费",
    "请登录",
    "身份验证",
    "安全验证",
    "风险提示",
    "环境异常",
    # The creator console renders this shell instead of the app when the stored
    # session is no longer accepted: "页面暂时无法打开 … 请重新登录". It never
    # mounts #sub-app, so without this marker the reader waited out its whole
    # page timeout and reported a structure change instead of a dead login.
    "页面暂时无法打开",
)
LOGIN_REQUIRED_SELECTORS = (
    ".login-mask",
    ".login-guide-container",
    ".login-img-code-wrapper",
    ".pc-login-verification-modal",
)
LOGIN_REQUIRED_DIALOG_SELECTORS = (
    ".semi-modal-content",
    'div[role="dialog"]',
)
NON_LOGIN_DIALOG_DISMISS_TEXTS = (
    "我知道了",
    "知道了",
    "好的",
    "确定",
    "确认",
    "稍后再说",
    "关闭",
)
NON_LOGIN_DIALOG_CLOSE_SELECTORS = (
    ".semi-modal-close",
    'button[aria-label="Close"]',
    'button[aria-label="关闭"]',
    '[aria-label="Close"]',
    '[aria-label="关闭"]',
)
AUTH_COOKIE_NAMES = {
    "sessionid",
    "sessionid_ss",
    "sid_guard",
    "sid_tt",
    "uid_tt",
    "uid_tt_ss",
}


async def _body_text_sample(page, limit=1200):
    try:
        return (await page.locator("body").inner_text(timeout=3000)).replace("\n", " ")[:limit]
    except Exception as exc:
        return f"BODY_TEXT_ERROR={exc!r}"


def _find_login_required_text(text):
    sample = text or ""
    for marker in LOGIN_REQUIRED_TEXTS:
        if marker in sample:
            return marker
    return None


@_bounded_browser_stage("login_check")
async def _page_has_login_required_prompt(page):
    for selector in LOGIN_REQUIRED_SELECTORS:
        locator = page.locator(selector).first
        try:
            if await locator.count() > 0 and await locator.is_visible(timeout=500):
                return True, f"visible selector {selector}"
        except Exception:
            continue

    for selector in LOGIN_REQUIRED_DIALOG_SELECTORS:
        locator = page.locator(selector)
        try:
            count = min(await locator.count(), 5)
        except Exception:
            continue

        for index in range(count):
            item = locator.nth(index)
            try:
                if not await item.is_visible(timeout=500):
                    continue
                dialog_text = (await item.inner_text(timeout=1000)).replace("\n", " ")
            except Exception:
                continue

            matched_text = _find_login_required_text(dialog_text)
            if matched_text:
                return True, (
                    f"visible dialog {selector} contains {matched_text!r}: "
                    f"{dialog_text[:300]}"
                )
            logger.debug(
                "Ignoring visible non-login dialog for selector %s: %s",
                selector,
                dialog_text[:160],
            )

    sample = await _body_text_sample(page)
    matched_text = _find_login_required_text(sample)
    if matched_text:
        return True, f"body contains {matched_text!r}: {sample[:300]}"
    return False, ""


async def ensure_not_login_required(page, account_name, stage):
    is_required, detail = await _page_has_login_required_prompt(page)
    if is_required:
        raise RuntimeError(f"login_required at {stage} for {account_name}: {detail}")


class BrowserDialogBlocked(RuntimeError):
    """A visible, unaudited dialog requires operator review, not a click."""
    category = "browser_dialog_blocked"


@_bounded_browser_stage("dismiss_dialogs")
async def _dismiss_non_login_dialogs(page, account_name, stage):
    # No harmless dialog content has been independently audited yet. A generic
    # "OK"/"Confirm" or close icon is not permission to accept unknown UI.
    for index, selector in enumerate(LOGIN_REQUIRED_DIALOG_SELECTORS):
        item = page.locator(f"{selector}:visible").first
        logger.info("Dialog query phase=count selectorIndex=%s stage=%s", index, stage)
        if await item.count() == 0:
            continue
        try:
            logger.info("Dialog query phase=text selectorIndex=%s stage=%s", index, stage)
            dialog_text = await item.inner_text(timeout=1000)
        except Exception:
            # A visible dialog whose contents cannot be read is also unsafe.
            raise BrowserDialogBlocked(
                f"browser_dialog_blocked at {stage}: visible dialog requires review"
            ) from None
        if _find_login_required_text(dialog_text):
            raise RuntimeError(f"login_required at {stage}: visible verification dialog")
        raise BrowserDialogBlocked(
            f"browser_dialog_blocked at {stage}: visible dialog requires review"
        )
    return 0


def _adopt_cookie_session_snapshot(user, session):
    # Do not replace runnable targets, owner, receipts or quota with a full row.
    for key in ("cookies", "login_generation", "browser_cookie_import_generation"):
        if key in session.account:
            user[key] = deepcopy(session.account[key])
        else:
            user.pop(key, None)


@_bounded_browser_stage("refresh_cookies")
async def refresh_stored_cookies_from_profile(context, user, account_name, *, cookie_session=None):
    # Without a captured generation/snapshot there is no safe compare-and-swap.
    if cookie_session is None:
        return False
    saved = await publish_profile_cookies(context, cookie_session)
    if saved:
        _adopt_cookie_session_snapshot(user, cookie_session)
        logger.info("Refreshed stored cookies for %s from verified persistent profile", account_name)
    return saved


def _is_stop_account_category(category):
    return _is_account_level_failure_category(category)


async def save_debug_artifacts(page, account_name, target_name, stage):
    if not get_config(force_reload=True).get("saveDebugArtifacts", False):
        return

    timestamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    stem = f"{timestamp}-{_safe_name(account_name)}-{_safe_name(target_name)}-{stage}"
    screenshot_path = debug_artifacts_dir / f"{stem}.png"
    html_path = debug_artifacts_dir / f"{stem}.html"

    await page.screenshot(path=str(screenshot_path), full_page=True)
    html_path.write_text(await page.content(), encoding="utf-8")
    logger.info("Saved debug artifacts at stage=%s for %s/%s", stage, account_name, target_name)


_SAAS_CHAT_INPUT_SELECTOR = '#sub-app [data-e2e="msg-input"] [contenteditable="true"]:visible'


@_bounded_browser_stage("locate_chat_input")
async def locate_chat_input(page):
    if await im_ui.is_saas_ui(page):
        selector = _SAAS_CHAT_INPUT_SELECTOR
        inputs = page.locator(selector)
        await inputs.first.wait_for(state="visible", timeout=10000)
        if await inputs.count() != 1:
            raise RuntimeError('friend_identity_unavailable: ambiguous SaaS editor')
        await inputs.first.click(timeout=5000)
        return inputs.first, selector
    selectors = [
        # The recorded creator editor has chat-input-nSWBco on the editable
        # itself; do not wait on an obsolete hashed class or global last editor.
        "#sub-app [class*='chat-input-'][contenteditable='true']:visible, "
        "#sub-app [class*='chat-input-'] [contenteditable='true']:visible",
        "xpath=//div[contains(@class, 'chat-input-dccKiL')]//div[@contenteditable='true']",
        "xpath=//div[@contenteditable='true' and @role='textbox']",
        "xpath=(//div[@contenteditable='true'])[last()]",
    ]

    last_error = None
    for selector in selectors:
        locator = page.locator(selector).first
        try:
            await locator.wait_for(state="visible", timeout=10000)
            await locator.click(timeout=5000)
            return locator, selector
        except Exception as exc:
            last_error = exc

    raise RuntimeError(f"Unable to locate chat input, last error: {last_error}")


@_bounded_browser_stage("read_chat_input")
async def read_chat_input_text(chat_input):
    try:
        return await chat_input.evaluate(
            """(node) => {
                const raw = node.innerText ?? node.textContent ?? "";
                return raw.trim();
            }"""
        )
    except Exception:
        return ""


def _message_probe_text(message):
    for line in str(message or "").splitlines():
        probe = line.strip()
        if probe:
            return probe
    return str(message or "").strip()


def _normalize_message_text(value):
    return "\n".join(
        line.strip()
        for line in str(value or "").replace("\r\n", "\n").replace("\r", "\n").split("\n")
        if line.strip()
    ).strip()


async def _type_browser_message_checked(chat_input, message, *, saas_editor_input=False):
    """Preserve drafts and require an exact readback; never dispatch Enter here."""
    async def read_exact():
        value = await chat_input.evaluate(
            '(node) => node.innerText ?? node.textContent ?? ""'
        )
        if not isinstance(value, str):
            raise RuntimeError("input_read_unavailable")
        return _normalize_message_text(value)

    if saas_editor_input:
        before = await _run_browser_stage("input_before_type", saas_editor.read_state(chat_input))
        if before == "unknown":
            raise RuntimeError("input_read_unavailable")
        nonempty = before != "empty"
    else:
        nonempty = bool(await _run_browser_stage("input_before_type", read_exact()))
    if nonempty:
        raise RuntimeError("input_nonempty_before_type")
    lines = message.split("\n")
    for index, line in enumerate(lines):
        await _run_browser_stage("type_message", chat_input.type(line, delay=50))
        if index < len(lines) - 1:
            await _run_browser_stage("type_newline", chat_input.press("Shift+Enter"))
    if saas_editor_input:
        actual = await _run_browser_stage("input_after_type", saas_editor.read_state(chat_input, message))
        matches = actual == "expected"
    else:
        actual = await _run_browser_stage("input_after_type", read_exact())
        matches = actual == _normalize_message_text(message)
    if not matches:
        raise RuntimeError("input_mismatch_after_type")
    logger.info("Browser input checked emptyBefore=True exactAfter=True")


async def _detect_send_failure_indicator(page):
    """Return the established failure indicator; extra UI flags are logs only."""
    try:
        indicator_js = """() => {
                // Red exclamation icon commonly used by chat UIs for failed sends.
                const failIcons = document.querySelectorAll(
                    "svg[class*='fail'], svg[class*='Fail'], svg[class*='error'], svg[class*='Error'],"
                    + " [class*='exclamation'], [class*='Exclamation'],"
                    + " [class*='retry'], [class*='Retry'], [class*='resend'], [class*='Resend']"
                );
                for (const el of failIcons) {
                    const r = el.getBoundingClientRect();
                    if (r.width > 0 && r.height > 0) {
                        // Climb up to find the associated message row text.
                        let row = el.closest("li, [role='listitem'], [class*='message'], [class*='Message'], [class*='item']");
                        let snippet = String(row?.innerText || "").slice(0, 40);
                        return "fail_icon(" + (el.className || "").slice(0, 60) + ") near=" + snippet;
                    }
                }
                // Explicit failure / retry text.
                const bodyText = String(document.body?.innerText || "");
                const failKeywords = ["发送失败", "重试", "重新发送", "send failed", "retry", "resend"];
                for (const kw of failKeywords) {
                    if (bodyText.includes(kw)) {
                        return "fail_text=" + kw;
                    }
                }
                return "";
            }"""
        from core.send_diagnostics import VISIBLE_UI_FEEDBACK_JS
        # Reuse the existing confirmation poll: no extra RPC, click or timer.
        # Keep legacy indicator independent if supplementary UI inspection fails.
        result = await page.evaluate("() => { const indicator=(" + indicator_js + ")(); let feedback={}; try { feedback=(" + VISIBLE_UI_FEEDBACK_JS + ")(); } catch (_) {} return {indicator,feedback}; }")
        feedback = result['feedback']
        if any(feedback.get(k) for k in ('send_failed', 'verification', 'login', 'busy', 'restriction')):
            logger.info("Visible send UI feedback: %s", json.dumps(feedback, sort_keys=True))
        return result['indicator']
    except Exception:
        return ""



async def start_im_send_observer(page, account_name, target_name, *, require_enabled=False,
                                 projection_key=None, dispatch_window=None):
    """Observe creator IM service calls for one browser send attempt."""
    from core.send_diagnostics import attach_passive_send_diagnostics
    diagnostics = attach_passive_send_diagnostics(page)
    state = {
        "enabled": False,
        "send_request_seen": False,
        "send_response_seen": False,
        "send_receipt": {},
        "send_request_projection": {},
        "mark_read_calls": [],
        "identity_security_token_calls": [],
        "events": [],
        "error": "",
    }
    pending = {}
    body_tasks = set()
    observer_owner = _BROWSER_OPERATION_OWNER.get()
    observer_activity = asyncio.Event()
    session = None
    finalized = False
    finalized_summary = None
    diagnostics_finished = False

    def finish_diagnostics():
        nonlocal diagnostics_finished
        if diagnostics_finished:
            return
        diagnostics_finished = True
        diagnostics.close()
        state["passive_diagnostics"] = diagnostics.snapshot()
        logger.info("Passive send diagnostics for %s/%s: %s", account_name, target_name,
                    json.dumps(state["passive_diagnostics"], ensure_ascii=True, sort_keys=True))

    async def detach_session():
        if session is not None:
            try:
                await session.detach()
            except Exception:
                pass

    try:
        session = await page.context.new_cdp_session(page)
        # No request-body retention hint here: CDP requestWillBeSent already
        # supplies postDataEntries when binary body capture is available, while
        # old/fake sessions implement the parameterless command only.
        await session.send("Network.enable")
        state["enabled"] = True
    except asyncio.CancelledError:
        finish_diagnostics()
        await detach_session()
        raise
    except Exception as exc:
        state["error"] = f"cdp_unavailable: {exc}"
        logger.warning("IM observer unavailable for %s/%s: %s", account_name, target_name, exc)
        await detach_session()
        if require_enabled:
            finish_diagnostics()
            raise interactive_emoji.EmojiUnavailable() from exc

        async def disabled_summary(extra_wait_seconds=0):
            try:
                if extra_wait_seconds:
                    await asyncio.sleep(extra_wait_seconds)
            finally:
                finish_diagnostics()
            return deepcopy(state)

        return disabled_summary

    def _trim(value, limit=220):
        return str(value or "")[:limit]

    def _call_kind(url):
        value = str(url or "")
        try:
            endpoint = urlsplit(value)
        except ValueError:
            return ""
        if (endpoint.scheme == "https" and endpoint.netloc.lower() in {"imapi.douyin.com", "imapi.douyin.com:443"}
                and endpoint.path in {"/v1/message/send", "/v1/message/send/"}):
            return "message_send"
        if "mark_read" in value:
            return "mark_read"
        if "identity_security_token" in value:
            return "identity_security_token"
        if "imapi.douyin.com" in value:
            return "imapi_other"
        return ""

    def _safe_url(url):
        return str(url or "").split("?", 1)[0]

    def _header_value(headers, name):
        target = name.lower()
        for key, value in (headers or {}).items():
            if str(key).lower() == target:
                return str(value)
        return ""

    def _decode_body(body):
        raw = body.get("body") or ""
        if body.get("base64Encoded"):
            try:
                return base64.b64decode(raw).decode("utf-8", errors="replace")
            except Exception:
                return ""
        return raw

    def _body_bytes(body):
        """Exact response bytes; text bodies are re-encoded (lossless for UTF-8)."""
        raw = body.get("body") or ""
        if body.get("base64Encoded"):
            try:
                return base64.b64decode(raw)
            except Exception:
                return b""
        return raw.encode("utf-8", errors="surrogateescape") if isinstance(raw, str) else bytes(raw)

    def _parse_json_body(text):
        try:
            return json.loads(text)
        except Exception:
            return None

    def _receipt_body_meta(data, body_text):
        meta = {"bodyLen": len(body_text or "")}
        if body_text:
            meta["bodySha256"] = hashlib.sha256(body_text.encode("utf-8", errors="replace")).hexdigest()
        if isinstance(data, dict):
            meta["jsonKeys"] = sorted(str(key) for key in data.keys())[:20]
            nested = data.get("data")
            if isinstance(nested, dict):
                meta["dataKeys"] = sorted(str(key) for key in nested.keys())[:20]
                for source_key, dest_key in (
                    ("server_message_id", "serverMessageId"),
                    ("message_id", "messageId"),
                    ("msg_id", "messageId"),
                    ("conversation_id", "conversationId"),
                    ("conversation_short_id", "conversationShortId"),
                ):
                    value = nested.get(source_key)
                    if value:
                        meta[dest_key] = _trim(value, 120)
            for source_key, dest_key in (
                ("server_message_id", "serverMessageId"),
                ("message_id", "messageId"),
                ("msg_id", "messageId"),
                ("conversation_id", "conversationId"),
                ("conversation_short_id", "conversationShortId"),
            ):
                value = data.get(source_key)
                if value:
                    meta[dest_key] = _trim(value, 120)
        return meta

    def _record(event):
        state["events"].append(event)
        if len(state["events"]) > 50:
            del state["events"][:-50]

    send_ids = set()

    def on_request(params):
        request = params.get("request") or {}
        url = request.get("url") or ""
        kind = _call_kind(url)
        if kind == "message_send" and dispatch_window is not None and not dispatch_window.is_set():
            return
        if params.get("requestId") in send_ids:
            state["ambiguous_send"] = True
            return
        if not kind:
            return
        request_id = params.get("requestId")
        if not request_id or finalized:
            return
        post_data = request.get("postData") or ""
        method = request.get("method") or ""
        is_send_post = kind == "message_send" and method.upper() == "POST"
        pending[request_id] = {"url": _safe_url(url), "kind": kind, "is_send_post": is_send_post}
        event = {"kind": "request", "call": kind, "url": _safe_url(url), "method": method,
                 "postLen": len(post_data)}
        if is_send_post:
            send_ids.add(request_id)
            raw_request, request_source = request_bytes(request)
            projection = parse_send_request(raw_request, projection_key) if raw_request else None
            state["send_request_projection"] = projection or {
                "schema": 1,
                "known": False,
                "source": request_source,
                "requestBytes": len(raw_request),
            }
            if projection is not None:
                state["send_request_projection"]["source"] = request_source
            event["requestSchemaKnown"] = projection is not None
            event["requestSource"] = request_source
            state["send_request_seen"] = True
            logger.info(
                "IM request projection v1 %s",
                json.dumps(state["send_request_projection"], ensure_ascii=True, sort_keys=True,
                           separators=(",", ":")),
            )
            logger.info("IM observer saw message send request for %s/%s url=%s postLen=%s", account_name, target_name, _trim(_safe_url(url), 160), len(post_data))
        _record(event)
        observer_activity.set()

    def on_response(params):
        request_id = params.get("requestId")
        item = pending.get(request_id)
        if not item or finalized:
            return
        response = params.get("response") or {}
        if item.get("is_send_post") and response.get("url") and _call_kind(response["url"]) != "message_send":
            state["ambiguous_send"] = True
            return
        kind = item.get("kind")
        headers = response.get("headers") or {}
        status = response.get("status")
        # Keep only values used by the bounded receipt projection. Raw CDP
        # response/header objects may contain identifiers and never need to be
        # retained after this callback.
        item["status"] = status
        item["logid"] = _header_value(headers, "x-tt-logid") or _header_value(headers, "x-tt-trace-log") or _header_value(headers, "x-tt-trace-id")
        logid = _header_value(headers, "x-tt-logid") or _header_value(headers, "x-tt-trace-log") or _header_value(headers, "x-tt-trace-id")
        event = {"kind": "response", "call": kind, "url": _safe_url(item.get("url")), "status": status}
        if logid:
            event["logid"] = _trim(logid, 120)
        _record(event)
        if item.get("is_send_post"):
            state["send_response_seen"] = True
            state["send_receipt"] = {"call": kind, "httpStatus": status, "ok": False, "pendingBody": True, "logid": _trim(logid, 120), "url": _safe_url(item.get("url"))}
            logger.info("IM observer saw message send response for %s/%s status=%s logid=%s", account_name, target_name, status, _trim(logid, 80))
        observer_activity.set()

    async def fetch_body(request_id):
        item = pending.get(request_id) or {}
        kind = item.get("kind") or ""
        url = item.get("url") or ""
        status = item.get("status")
        logid = item.get("logid") or ""
        try:
            body = await session.send("Network.getResponseBody", {"requestId": request_id})
            body_text = _decode_body(body)
            data = _parse_json_body(body_text)
            http_ok = isinstance(status, (int, float)) and 200 <= status < 300
            json_ok = _json_body_success(data)
            receipt_ok = bool(
                http_ok
                and (
                    json_ok is True
                    if item.get("is_send_post")
                    else json_ok is not False
                )
            )
            receipt = {"call": kind, "httpStatus": status, "ok": receipt_ok, "jsonParsed": isinstance(data, dict), "logid": _trim(logid, 120), "url": _safe_url(url)}
            # Persist metadata for ancillary read calls only. A message_send body
            # may contain IDs or message-related fields; its strict projection
            # below is the complete persisted representation.
            if not item.get("is_send_post"):
                receipt.update(_receipt_body_meta(data, body_text))
            if json_ok is not None:
                receipt["jsonOk"] = bool(json_ok)
            if item.get("is_send_post"):
                if data is None:
                    # The creator page gets a binary protobuf receipt; read the
                    # accept/refuse codes from it instead of giving up.
                    receipt["bodyBase64"] = bool(body.get("base64Encoded"))
                    proto = parse_send_response(_body_bytes(body))
                    if proto is not None:
                        receipt["protoParsed"] = True
                        receipt["protoOk"] = bool(proto["ok"])
                        receipt["protoStatusCode"] = proto["statusCode"]
                        receipt["protoSendStatus"] = proto["sendStatus"]
                        receipt["protoCheckCode"] = proto["checkCode"]
                        # Strict protobuf IDs leave only bounded fingerprints;
                        # raw IDs never enter persisted receipts or logs.
                        if proto.get("serverMessageFingerprint"):
                            receipt["serverMessageFingerprint"] = proto["serverMessageFingerprint"]
                        if proto.get("clientMessageFingerprint"):
                            receipt["clientMessageFingerprint"] = proto["clientMessageFingerprint"]
                        receipt["clientMessageIdShape"] = proto["clientMessageIdShape"]
                        receipt["protoRefusalUnderstood"] = proto["refusalUnderstood"]
                        if proto["checkCodes"]:
                            receipt["protoCheckCodes"] = dict(proto["checkCodes"])
                        receipt["protoCheckHintPresent"] = bool(proto["checkHintPresent"])
                        if proto["checkHints"]:
                            receipt["protoCheckHints"] = list(proto["checkHints"])
                        if proto["checkMessageType"] is not None:
                            receipt["protoCheckMessageType"] = proto["checkMessageType"]
                        if proto["checkMessageShape"]:
                            receipt["protoCheckMessageShape"] = list(proto["checkMessageShape"])
                        if proto["checkDecision"]:
                            receipt["protoCheckDecision"] = dict(proto["checkDecision"])
                        receipt["protoCheckExtra"] = dict(proto["checkExtra"])
                        receipt["protoCheckTemplate"] = dict(proto["checkTemplate"])
                        receipt["ok"] = bool(http_ok and proto["ok"])
                # A refusal code is the server's answer even when the envelope
                # is not JSON, so it has to reach the sender as a refusal
                # instead of an unreadable receipt.
                rejection = _extract_send_rejection(data, body_text)
                if rejection:
                    receipt["rejection"] = rejection
                    receipt["ok"] = False
                    if receipt.get("protoParsed"):
                        receipt["protoOk"] = False
            if not receipt["ok"]:
                # Keep only the parsed business code, not the body or message
                # text: this reason is persisted and appears in downloadable logs.
                rejection = _receipt_rejection(receipt)
                receipt["reason"] = (
                    f'{rejection["key"]}={rejection["value"]}'
                    if rejection else 'send_receipt_not_accepted'
                )
            if item.get("is_send_post") and not finalized:
                state["send_receipt"] = receipt
                if streak_state.platform_refusal(receipt):
                    state["platform_refusal"] = receipt
                _record({"kind": "body", "call": kind, "status": status, "ok": receipt["ok"], "jsonParsed": receipt["jsonParsed"], "protoParsed": bool(receipt.get("protoParsed")), "protoOk": receipt.get("protoOk"), "bodyBase64": receipt.get("bodyBase64"), "logid": receipt.get("logid", ""), "reason": receipt.get("reason", "")})
            elif kind == "mark_read" and not finalized:
                state["mark_read_calls"].append(receipt)
                _record({"kind": "body", "call": kind, "status": status, "ok": receipt["ok"]})
            elif kind == "identity_security_token" and not finalized:
                has_token = isinstance(data, dict) and bool((data.get("data") or {}).get("identity_security_token"))
                receipt["hasToken"] = has_token
                receipt.pop("reason", None)
                state["identity_security_token_calls"].append(receipt)
                _record({"kind": "body", "call": kind, "status": status, "ok": receipt["ok"], "hasToken": has_token})
            elif not finalized:
                _record({"kind": "body", "call": kind, "status": status, "ok": receipt["ok"]})
        except Exception as exc:
            error = _trim(exc, 160)
            if not finalized:
                _record({"kind": "body_error", "call": kind, "url": _safe_url(url), "error": error})
                if item.get("is_send_post"):
                    state["send_receipt"] = {"call": kind, "httpStatus": status, "ok": False, "logid": _trim(logid, 120), "url": _safe_url(url), "reason": f"response_body_unavailable: {error}"}
        finally:
            pending.pop(request_id, None)
            observer_activity.set()

    def on_loading_finished(params):
        request_id = params.get("requestId")
        item = pending.get(request_id)
        if item is not None and not item.get("bodyFetchStarted") and not finalized:
            # Atomically claim this CDP request before scheduling the coroutine;
            # duplicate loadingFinished callbacks must never start two readers.
            item["bodyFetchStarted"] = True
            task = _track_browser_operation(
                asyncio.create_task(fetch_body(request_id)), owner=observer_owner
            )
            body_tasks.add(task)
            def body_finished(done):
                body_tasks.discard(done)
                observer_activity.set()
            task.add_done_callback(body_finished)
            observer_activity.set()

    session.on("Network.requestWillBeSent", on_request)
    session.on("Network.responseReceived", on_response)
    session.on("Network.loadingFinished", on_loading_finished)

    async def summary(extra_wait_seconds=3):
        nonlocal finalized, finalized_summary
        if finalized_summary is not None:
            return deepcopy(finalized_summary)
        deadline = asyncio.get_running_loop().time() + max(0, extra_wait_seconds)
        try:
            while True:
                receipt = state["send_receipt"]
                # A parsed response body is a definitive server receipt. Without
                # one, retain the caller's existing budget for late CDP events.
                if state.get("platform_refusal") or (state["send_response_seen"] and receipt
                        and not receipt.get("pendingBody") and not send_ids.intersection(pending)):
                    break
                remaining = deadline - asyncio.get_running_loop().time()
                if remaining <= 0:
                    break
                observer_activity.clear()
                try:
                    await asyncio.wait_for(observer_activity.wait(), timeout=remaining)
                except asyncio.TimeoutError:
                    break
            # Do not extend the pre-existing receipt budget: readers that did
            # not finish within it are cooperatively cancelled and stay owned
            # by the account until they actually acknowledge cancellation.
            for task in tuple(body_tasks):
                if not task.done():
                    task.cancel()
        finally:
            # Cancellation of the summary is also a reader shutdown request.
            # It is deliberately non-blocking: an uncooperative reader remains
            # in the account owner set and therefore prevents lock release.
            for task in tuple(body_tasks):
                if not task.done():
                    task.cancel()
            finalized = True
            # A finalized observer must not accept a late response body into a
            # later summary, nor keep receiving future CDP events.
            for event, callback in (
                ("Network.requestWillBeSent", on_request),
                ("Network.responseReceived", on_response),
                ("Network.loadingFinished", on_loading_finished),
            ):
                try:
                    session.remove_listener(event, callback)
                except Exception:
                    pass
            finish_diagnostics()
            if len(send_ids) > 1 or state.get("ambiguous_send"):
                state["ambiguous_send"] = True
                state["send_receipt"] = {"ok": False, "reason": "ambiguous_send_requests"}
            if state.get("platform_refusal"):
                state["send_receipt"] = state.pop("platform_refusal")
            finalized_summary = deepcopy(state)
            await detach_session()
        return deepcopy(finalized_summary)

    return summary

async def _saas_own_messages_today(page):
    # Public component: MessageBoxContentisFromMe + msg-item-content; only
    # the message's own text renderer and explicit Date metadata count.
    now = datetime.now(_schedule_timezone())
    start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    return await page.evaluate(r"""({start,end}) => {
      const panels=[...document.querySelectorAll('#sub-app .componentsRightPanelwrapper')].filter(e=>e.getClientRects().length);
      if(panels.length!==1)return [];
      const result=[];
      for(const node of panels[0].querySelectorAll('[data-e2e="msg-item-content"]')){
        if(!node.getClientRects().length)continue;
        const row=node.closest('.MessageBoxContentcolumnBox');
        if(!row?.classList.contains('MessageBoxContentisFromMe'))continue;
        const texts=[...node.querySelectorAll('.MessageItemTextbubbleTextContent')].filter(e=>e.getClientRects().length);
        if(texts.length!==1)continue;
        const key=Object.keys(node).find(k=>k.startsWith('__reactFiber'));
        let fiber=key&&node[key],message=null;
        for(let i=0;fiber&&i<=6;i++,fiber=fiber.return){
          if(fiber.memoizedProps?.message){message=fiber.memoizedProps.message;break;}
        }
        if(message?.isFromMe!==true || !(message.createdAt instanceof Date))continue;
        const at=message.createdAt.getTime();if(!(at>=start&&at<end))continue;
        const text=texts[0].innerText.trim();if(!text)continue;
        const r=node.getBoundingClientRect();
        const id=message.clientId;
        const clientId=typeof id==='string' && id.length<=128 ? id : null;
        result.push({text,clientId,createdMs:at,centerX:r.left+r.width/2,centerY:r.top+r.height/2,top:r.top,bottom:r.bottom,right:r.right,className:row.className.slice(0,240)});
      }
      return result;
    }""", {"start":start.timestamp()*1000,"end":(start+timedelta(days=1)).timestamp()*1000})


@_bounded_browser_stage("last_message_read")
async def snapshot_last_own_message(page, chat_input=None):
    try:
        if await im_ui.is_saas_ui(page):
            messages = await _saas_own_messages_today(page)
            return messages[-1] if messages else None
        return await page.evaluate(
            r"""() => {
                // ---- DOM structure (douyin creator private message) ----
                // Each row is <div class="box-item-W0TV01 ...">...</div>.
                //   - time separator:   class contains "time-" (e.g. time-Tl7Z4j)
                //   - own message:       class contains "is-me"   (e.g. is-me-cb9NAa)
                //   - peer message:      no "is-me" and no "time-"
                // Text is inside <pre class="text-...">.

                const allRows = Array.from(
                    document.querySelectorAll("[class*='box-item-']")
                ).filter(el => {
                    const r = el.getBoundingClientRect();
                    return r.width > 0 && r.height > 0;
                });

                // Walk backwards to find the boundary: first time separator that
                // indicates yesterday or earlier. Everything after it is "today".
                let todayStart = 0;
                for (let i = allRows.length - 1; i >= 0; i--) {
                    const cls = String(allRows[i].className || "");
                    if (!cls.includes("time-")) continue;
                    const label = String(allRows[i].innerText || "").trim();
                    // "今天" / "刚刚" / "N分钟前" / pure time like "11:01" => today
                    // "昨天" / "星期X" / "2026-..." => not today
                    if (/^(昨天|星期|20\d{2}-)/.test(label)) {
                        todayStart = i + 1;
                        break;
                    }
                }

                // From bottom, find the last own-message row within today's section.
                for (let i = allRows.length - 1; i >= todayStart; i--) {
                    const cls = String(allRows[i].className || "");
                    if (!cls.includes("is-me")) continue;
                    if (cls.includes("time-")) continue;
                    const pre = allRows[i].querySelector("pre, [class*='text-']");
                    const text = String(pre?.innerText || allRows[i].innerText || "").trim();
                    if (!text) continue;
                    const rect = allRows[i].getBoundingClientRect();
                    return {
                        text,
                        centerX: rect.left + rect.width / 2,
                        centerY: rect.top + rect.height / 2,
                        top: rect.top,
                        bottom: rect.bottom,
                        right: rect.right,
                        className: cls.slice(0, 240),
                    };
                }
                return null;
            }""",
        )
    except BrowserStageTimeout:
        raise
    except Exception as exc:
        logger.debug("Unable to snapshot last own message: %s", exc)
        return None


@_bounded_browser_stage("last_message_count")
async def count_today_own_message_matches(page, target_text):
    """Count how many of *target_text* appear in today's own-message bubbles."""
    try:
        if await im_ui.is_saas_ui(page):
            messages = await _saas_own_messages_today(page)
            expected = _normalize_message_text(target_text)
            return sum(_normalize_message_text(item['text']) == expected for item in messages)
        return await page.evaluate(
            r"""(targetText) => {
                const allRows = Array.from(
                    document.querySelectorAll("[class*='box-item-']")
                ).filter(el => {
                    const r = el.getBoundingClientRect();
                    return r.width > 0 && r.height > 0;
                });
                let todayStart = 0;
                for (let i = allRows.length - 1; i >= 0; i--) {
                    const cls = String(allRows[i].className || "");
                    if (!cls.includes("time-")) continue;
                    const label = String(allRows[i].innerText || "").trim();
                    if (/^(昨天|星期|20\d{2}-)/.test(label)) {
                        todayStart = i + 1;
                        break;
                    }
                }
                let count = 0;
                for (let i = todayStart; i < allRows.length; i++) {
                    const cls = String(allRows[i].className || "");
                    if (!cls.includes("is-me")) continue;
                    if (cls.includes("time-")) continue;
                    const pre = allRows[i].querySelector("pre, [class*='text-']");
                    const text = String(pre?.innerText || allRows[i].innerText || "").trim();
                    if (text === targetText) count++;
                }
                return count;
            }""",
            _normalize_message_text(target_text),
        )
    except Exception:
        return 0


@_bounded_browser_stage("visible_message_count")
async def count_visible_message_matches(page, message, chat_input=None):
    probe = _message_probe_text(message)
    if not probe:
        return 0

    locator = page.locator(f"text={probe}")
    try:
        count = await locator.count()
    except Exception:
        return 0

    input_box = None
    if chat_input is not None:
        try:
            input_box = await chat_input.bounding_box(timeout=1000)
        except Exception:
            input_box = None

    visible_count = 0
    for index in range(min(count, 200)):
        try:
            item = locator.nth(index)
            if not await item.is_visible(timeout=500):
                continue
            if await item.evaluate("(node) => Boolean(node.closest('[contenteditable=\"true\"]'))"):
                continue
            if input_box:
                box = await item.bounding_box(timeout=500)
                if not box:
                    continue
                center_x = box["x"] + box["width"] / 2
                center_y = box["y"] + box["height"] / 2
                in_chat_column = (
                    input_box["x"] - 80
                    <= center_x
                    <= input_box["x"] + input_box["width"] + 80
                )
                above_input = center_y < input_box["y"] + input_box["height"] + 80
                if not (in_chat_column and above_input):
                    continue
            visible_count += 1
        except Exception:
            continue
    return visible_count


_MESSAGE_CONFIRM_BUDGET_SECONDS = 8
_MESSAGE_CONFIRM_POLL_SECONDS = 1


async def _confirm_saas_message(page, chat_input, message, before_snapshot, before_indicator, since_ms):
    """Require independent evidence for the editor and the new own bubble."""
    expected = _normalize_message_text(message)
    previous_id = (before_snapshot or {}).get('clientId')
    previous_at = (before_snapshot or {}).get('createdMs')
    if before_indicator is None:
        before_indicator = await _detect_send_failure_indicator(page)
    deadline = asyncio.get_running_loop().time() + _MESSAGE_CONFIRM_BUDGET_SECONDS
    while True:
        await asyncio.sleep(_MESSAGE_CONFIRM_POLL_SECONDS)
        editor_state = await _run_browser_stage('read_chat_input', saas_editor.read_state(chat_input))
        failure = await _detect_send_failure_indicator(page)
        if failure and failure != before_indicator:
            return False, 'send failure indicator detected: SaaS page'
        snapshot = await snapshot_last_own_message(page, chat_input=chat_input)
        bubble_seen = False
        if snapshot and expected and _normalize_message_text(snapshot.get('text')) == expected:
            observed_at = snapshot.get('createdMs')
            observed_id = snapshot.get('clientId')
            bubble_seen = bool(
                observed_id and observed_id != previous_id
                and isinstance(observed_at, (int, float)) and observed_at >= since_ms
                and (previous_at is None or observed_at >= previous_at)
                and (not before_snapshot or previous_id)
            )
        if editor_state == 'empty' and bubble_seen:
            return True, 'last own message matches sent text; chat input cleared'
        if asyncio.get_running_loop().time() >= deadline:
            logger.info('SaaS send UI evidence editor=%s newOwnBubble=%s', editor_state, bubble_seen)
            if editor_state != 'empty':
                return False, 'SaaS chat input not confirmed clear'
            return False, 'chat input cleared but no new own message bubble was confirmed'


@_bounded_browser_stage("confirm_message", cancel_grace_seconds=.5)
async def confirm_message_sent(page, chat_input, message, before_snapshot=None, before_indicator=None, *, saas_since_ms=None):
    if saas_since_ms is not None:
        return await _confirm_saas_message(page, chat_input, message, before_snapshot, before_indicator, saas_since_ms)
    expected_message = _normalize_message_text(message)
    before_signature = None
    if before_snapshot:
        before_signature = (
            before_snapshot.get("text"),
            round(float(before_snapshot.get("centerY") or 0), 1),
            round(float(before_snapshot.get("right") or 0), 1),
        )
    # Record how many times the target text already appears today so we can
    # detect a *new* occurrence even if the last-own-message slot was taken by
    # a manual send from the user's phone.
    before_count = await count_today_own_message_matches(page, expected_message)
    # Baseline the page-wide send-failure indicator *before* judging this
    # attempt. The indicator scan covers the whole page, so a failure marker
    # left over from an earlier attempt in the same conversation (or anywhere
    # else in the DOM) would otherwise veto the bubble and count evidence of a
    # send the server actually accepted. Only an indicator that is new or
    # changed after the send is treated as evidence about *this* message.
    if before_indicator is None:
        before_indicator = await _detect_send_failure_indicator(page)

    last_input_text = ""
    last_snapshot = None
    deadline = asyncio.get_running_loop().time() + 8
    while True:
        await asyncio.sleep(1)
        last_input_text = await read_chat_input_text(chat_input)
        # Fail fast if the page shows a send-failure indicator (red exclamation,
        # retry button, or explicit failure text) before we even check the
        # bubble — but only when it is new or changed relative to the
        # pre-send baseline; an unchanged one is a leftover.
        failure_indicator = await _detect_send_failure_indicator(page)
        if failure_indicator and failure_indicator != before_indicator:
            return False, f"send failure indicator detected: {failure_indicator}"
        last_snapshot = await snapshot_last_own_message(page, chat_input=chat_input)
        last_signature = None
        if last_snapshot:
            last_signature = (
                last_snapshot.get("text"),
                round(float(last_snapshot.get("centerY") or 0), 1),
                round(float(last_snapshot.get("right") or 0), 1),
            )
        if (
            not last_input_text
            and last_snapshot
            and _normalize_message_text(last_snapshot.get("text")) == expected_message
            and last_signature != before_signature
        ):
            return (
                True,
                "last own message matches sent text; chat input cleared",
            )
        # Count fallback: even if the last own bubble is not our message (e.g.
        # the user sent something else from their phone), a new occurrence of
        # the target text today means our send went through.
        if (
            not last_input_text
            and not last_snapshot
        ):
            after_count = await count_today_own_message_matches(page, expected_message)
            if after_count > before_count:
                return (
                    True,
                    "count fallback: new own message with target text appeared today",
                )
        if asyncio.get_running_loop().time() >= deadline:
            break

    if last_input_text:
        return False, f"chat input still contains: {last_input_text!r}"
    # Final count fallback before giving up.
    after_count = await count_today_own_message_matches(page, expected_message)
    if after_count > before_count:
        return (
            True,
            "count fallback at deadline: new own message with target text appeared today",
        )
    if last_snapshot:
        return False, (
            "last own message did not match sent text: "
            f"expected={expected_message!r} actual={last_snapshot.get('text')!r}"
        )
    return (
        False,
        "chat input cleared but no new own message bubble was confirmed",
    )


async def find_visible_spark_message_candidate(page, chat_input=None, candidates=None):
    messages = []
    for candidate in candidates or build_message_candidates():
        probe = _message_probe_text(candidate)
        if probe and probe not in messages:
            messages.append(probe)

    for candidate in messages:
        try:
            if await count_visible_message_matches(page, candidate, chat_input=chat_input) > 0:
                return candidate
        except Exception:
            continue
    return ""


from core.task_rejections import (
    BrowserSendRejected,
    SEND_REJECTION_CODE_KEYS,
    _SEND_REJECTION_PATTERNS,
    _coerce_rejection_code,
    _extract_send_rejection,
    _json_body_success,
    _receipt_rejection,
    _rejection_from_json,
    _rejection_from_raw_text,
    _should_persist_recovered_browser_evidence,
)  # noqa: F401


async def detect_message_already_sent(page, chat_input, message, before_snapshot=None):
    try:
        if chat_input is not None:
            sent_ok, detail = await confirm_message_sent(
                page,
                chat_input,
                message,
                before_snapshot=before_snapshot,
            )
            if sent_ok:
                return True, detail
    except BrowserStageTimeout:
        raise
    except Exception:
        pass

    return False, ""


def classify_browser_failure(stage, exc):
    if isinstance(exc, session_check.SessionError):
        return exc.category
    if getattr(exc, 'category', None) == 'browser_resource_unavailable':
        return 'browser_resource_unavailable'
    if isinstance(exc, BrowserDialogBlocked):
        return exc.category
    if isinstance(exc, BrowserStageTimeout):
        return exc.category
    if isinstance(exc, identity_security.IdentitySecurityError):
        return exc.category
    if isinstance(exc, interactive_emoji.EmojiUnavailable):
        return 'interactive_emoji_unavailable'
    if isinstance(exc, BrowserSendRejected):
        # The server answered with a refusal code: that is a decision about this
        # message, not a transport hiccup worth retrying within the day.
        return "send_rejected"
    detail = str(exc or "")
    lowered = detail.lower()

    if "group_not_found" in lowered:
        return "group_not_found"
    if "group_identity_unavailable" in lowered:
        return "group_identity_unavailable"
    if "friend_list_empty" in lowered:
        return "friend_list_empty"
    if "friend_list_unavailable" in lowered:
        return "friend_list_unavailable"
    if "friend_list_incomplete" in lowered:
        return "friend_list_incomplete"
    if "login_required" in lowered:
        return "login_required"
    if any(token in detail for token in LOGIN_REQUIRED_TEXTS):
        return "login_required"
    if "page crashed" in lowered or "target page, context or browser has been closed" in lowered:
        return "page_crashed"
    if "timeout" in lowered:
        if stage in {"open_creator_home", "open_chat_page"}:
            return "navigation_timeout"
        if stage == "locate_chat_input":
            return "chat_input_timeout"
        if stage == "friend_list":
            return "friend_list_timeout"
        return "timeout"
    if "unable to locate chat input" in lowered:
        return "chat_input_not_found"
    if "could not find the friend list scroll container" in lowered:
        return "friend_list_container_missing"
    if "chat input still contains" in lowered or "visible message count did not increase" in lowered:
        return "send_unconfirmed"
    if "missing targets" in lowered:
        return "friend_not_found"
    if stage in {"open_creator_home", "open_chat_page"}:
        return "navigation_failed"
    return "unknown"


class FriendListUnavailableError(RuntimeError):
    pass


class FriendListEmptyError(RuntimeError):
    """The page proved the filtered list is empty (end/empty marker persisted).

    A genuinely empty list is a complete read, not a page failure: callers end
    the scan instead of retrying or pausing the whole account.
    """


class FriendListIncompleteError(RuntimeError):
    pass


class GroupTargetSelectionError(FriendListUnavailableError):
    def __init__(self, errors):
        self.errors = errors
        super().__init__("one or more bound group targets could not be selected")




ACCOUNT_LEVEL_FAILURE_CATEGORIES = {
    "account_identity_mismatch", "browser_page_unavailable",
    "group_identity_unavailable",
    "browser_resource_unavailable",
    "browser_dialog_blocked",
    "browser_stage_timeout",
    "browser_cleanup_blocked",
    "identity_security_unavailable",
    "identity_verification_required",
    "login_required",
    "friend_list_unavailable",
    "friend_list_timeout",
    "friend_list_incomplete",
    "friend_list_container_missing",
    "navigation_timeout",
    "navigation_failed",
    "page_crashed",
    "friend_identity_mismatch",
    "friend_identity_unavailable",
}


TEMPORARY_ACCOUNT_FAILURE_CATEGORIES = {
    "browser_page_unavailable",
    "browser_resource_unavailable",
    "browser_stage_timeout",
    "identity_security_unavailable",
    "friend_list_unavailable",
    "friend_list_timeout",
    "friend_list_incomplete",
    "friend_list_container_missing",
    "navigation_timeout",
    "navigation_failed",
    "page_crashed",
    "protocol_sender_failed",
    "timeout",
}


def _is_account_level_failure_category(category):
    return category in ACCOUNT_LEVEL_FAILURE_CATEGORIES


def _target_display_name(target):
    if isinstance(target, dict):
        for key in ("name", "displayName", "nickname", "username", "unique_id", "uid"):
            value = str(target.get(key) or "").strip()
            if value:
                return value
        return ""
    return str(target or "").strip()


def _scan_key(value):
    norm = _normalize_target_name(value)
    if norm:
        return norm
    raw = str(value or '').replace('\r', ' ').replace('\n', ' ')
    return ('raw:' + raw) if raw else ''


def _build_normalized_target_map(targets):
    normalized_targets = {}
    for target in targets or []:
        display_name = _target_display_name(target)
        normalized_name = _scan_key(display_name)
        if normalized_name:
            normalized_targets[normalized_name] = display_name
    return normalized_targets


def _normalized_target_order(targets):
    ordered = []
    seen = set()
    for target in targets or []:
        normalized_name = _scan_key(_target_display_name(target))
        if normalized_name and normalized_name not in seen:
            seen.add(normalized_name)
            ordered.append(normalized_name)
    return ordered


async def _locator_count_with_timeout(locator, account_name, stage, label, timeout_seconds=3):
    try:
        return await asyncio.wait_for(locator.count(), timeout=timeout_seconds)
    except asyncio.TimeoutError:
        logger.warning(
            "Account %s locator count timed out at %s label=%s after %ss",
            account_name,
            stage,
            label,
            timeout_seconds,
        )
        return None


async def _first_non_empty_locator(page, selectors):
    for selector in selectors:
        # Cached inactive tabs may precede the active list in DOM order.
        # Filter before the bounded probe, and return only visible rows.
        locator = page.locator(selector).filter(visible=True)
        count = await _locator_count_with_timeout(
            locator,
            "unknown",
            "first_non_empty_locator",
            selector,
        )
        if count is None:
            continue
        for index in range(min(count, 5)):
            item = locator.nth(index)
            try:
                if await item.is_visible(timeout=500):
                    return selector, locator
            except Exception:
                continue
    return "", None


async def _selector_visible(page, selectors):
    for selector in selectors:
        locator = page.locator(selector).filter(visible=True)
        try:
            count = await _locator_count_with_timeout(
                locator,
                "unknown",
                "selector_visible",
                selector,
            )
            if count and await locator.first.is_visible(timeout=500):
                return selector
        except Exception:
            continue
    return ""


async def _click_first_visible_locator(candidates, account_name, stage):
    last_error = None
    for label, locator in candidates:
        try:
            count = await _locator_count_with_timeout(
                locator,
                account_name,
                stage,
                label,
            )
            count = min(count or 0, 5)
        except Exception as exc:
            last_error = exc
            continue

        for index in range(count):
            item = locator.nth(index)
            try:
                if not await item.is_visible(timeout=800):
                    continue
                await item.click(timeout=3000)
                logger.info("Account %s clicked %s at %s", account_name, label, stage)
                return True
            except Exception as exc:
                last_error = exc
                continue
    if last_error:
        logger.debug("Account %s could not click a visible locator at %s: %s", account_name, stage, last_error)
    return False


async def _sender_chat_variant_is_saas(page):
    legacy_confirmed = False
    async def legacy_probe():
        nonlocal legacy_confirmed
        selector = await _selector_visible(page, (
            '#sub-app li.semi-list-item',
            '#sub-app [class*="item-header-name-"]',
            '#sub-app [role="tab"]',
        ))
        legacy_confirmed = bool(selector)
        return legacy_confirmed
    saas = await im_ui.wait_for_saas_ui(
        page, timeout_ms=SENDER_SAAS_DETECT_TIMEOUT_MS, legacy_probe=legacy_probe)
    if not saas and not legacy_confirmed:
        raise FriendListUnavailableError('friend_list_unavailable: 未识别到已就绪的新旧私信页面')
    return saas


async def _require_saas_filter(page, kind):
    try:
        activated = await im_ui.activate_saas_filter(page, kind)
    except im_ui.SaasFilterError as exc:
        raise FriendListUnavailableError(f"friend_list_unavailable: SaaS {kind} filter: {exc}") from exc
    if not activated:
        raise FriendListUnavailableError(f"friend_list_unavailable: SaaS {kind} filter page changed")


async def _open_friends_tab(page, account_name, fallback_selector, target_selectors):
    await _dismiss_non_login_dialogs(page, account_name, "before_open_friends_tab")
    if await _sender_chat_variant_is_saas(page):
        await _require_saas_filter(page, "friend")
        return "saas_verified"
    # Group and friend rows use the same DOM shape.  A visible row therefore
    # proves neither that the friends tab is active nor that it is safe to
    # select from it; always explicitly open the friends tab first.
    del target_selectors

    sub_app = page.locator('xpath=//*[@id="sub-app"]')
    text_selector = (
        'xpath=//*[@id="sub-app"]//*[self::div or self::button or self::span or @role="tab"]'
        '[contains(normalize-space(.), "朋友") or contains(normalize-space(.), "好友") '
        'or contains(normalize-space(.), "互关")]'
    )
    page_text_selector = (
        'xpath=//*[self::div or self::button or self::span or @role="tab" or @role="button"]'
        '[contains(normalize-space(.), "朋友私信") or contains(normalize-space(.), "好友私信") '
        'or contains(normalize-space(.), "朋友") or contains(normalize-space(.), "好友") '
        'or contains(normalize-space(.), "互关")]'
    )
    candidates = [
        ("page tab text 朋友私信", page.get_by_text("朋友私信", exact=True)),
        ("page tab text 好友私信", page.get_by_text("好友私信", exact=True)),
        ("tab text 朋友", sub_app.get_by_text("朋友", exact=True)),
        ("tab text 好友", sub_app.get_by_text("好友", exact=True)),
        ("tab text 互关", sub_app.get_by_text("互关", exact=True)),
        ("tab text 朋友私信", sub_app.get_by_text("朋友私信", exact=True)),
        ("tab text 好友私信", sub_app.get_by_text("好友私信", exact=True)),
        ("sub-app friend tab text", page.locator(text_selector)),
        ("page friend tab text", page.locator(page_text_selector)),
        ("fallback friends tab xpath", page.locator(fallback_selector)),
    ]
    if await _click_first_visible_locator(candidates, account_name, "open_friends_tab"):
        await asyncio.sleep(2)
        return "clicked"

    await page.wait_for_selector(fallback_selector, timeout=30000)
    await page.locator(fallback_selector).click(timeout=5000)
    logger.info("Account %s clicked fallback friends tab after explicit wait", account_name)
    await asyncio.sleep(1)
    return "fallback_wait_clicked"


GROUP_TARGET_PREFIXES = ("群聊：", "群聊:")


def parse_chat_target(target_name):
    """Return a configured target namespace and its creator-page label."""
    raw = str(target_name or "").strip()
    for prefix in GROUP_TARGET_PREFIXES:
        if raw.startswith(prefix):
            return "group", raw[len(prefix):].strip()
    return "friend", raw


def target_match_key(target_name):
    kind, visible_name = parse_chat_target(target_name)
    return kind, _normalize_target_name(visible_name)


def get_bound_group_conversation_id(account, target):
    """Return the durable group conversation binding for either accepted prefix."""
    if target_match_key(target)[0] != "group":
        return None
    bindings = account.get("group_target_bindings", {}) if isinstance(account, dict) else {}
    if not isinstance(bindings, dict):
        return None
    wanted = target_match_key(target)
    for configured, conversation_id in bindings.items():
        if target_match_key(configured) == wanted:
            value = str(conversation_id or "")
            return value if value.isdigit() and 10 <= len(value) <= 25 else None
    return None


def _dedupe_group_target_aliases(targets):
    """Keep one configured spelling for each explicit group target."""
    result = []
    seen_groups = set()
    for target in targets:
        kind, name_key = target_match_key(target)
        if kind == "group":
            if name_key in seen_groups:
                continue
            seen_groups.add(name_key)
        result.append(target)
    return result


async def _open_groups_tab(page, account_name):
    await _dismiss_non_login_dialogs(page, account_name, "before_open_groups_tab")
    if await _sender_chat_variant_is_saas(page):
        await _require_saas_filter(page, "group")
        return
    sub_app = page.locator('xpath=//*[@id="sub-app"]')
    candidates = [
        ("page role tab 群消息", page.get_by_role("tab", name="群消息", exact=True)),
        ("page tab text 群消息", page.get_by_text("群消息", exact=True)),
        ("sub-app tab text 群消息", sub_app.get_by_text("群消息", exact=True)),

    ]
    if await _click_first_visible_locator(candidates, account_name, "open_groups_tab"):
        await asyncio.sleep(2)
        if await _group_tab_is_active(page, account_name):
            return
    raise FriendListUnavailableError(
        f"group_list_unavailable for {account_name}: 群消息 tab is not active"
    )


async def _group_tab_is_active(page, account_name):
    """Trust group rows only while the exact group filter is selected."""
    if await im_ui.is_saas_ui(page):
        return await im_ui.saas_filter_is_active(page, "group")
    locator = page.get_by_role("tab", name="群消息", exact=True)
    count = await _locator_count_with_timeout(
        locator, account_name, "verify_groups_tab", "role=tab[name=群消息]"
    )
    for index in range(min(count or 0, 5)):
        tab = locator.nth(index)
        try:
            if not await tab.is_visible(timeout=800):
                continue
            if (await tab.get_attribute("aria-selected")) == "true":
                return True
        except Exception:
            continue
    return False


_GROUP_HEADER_SELECTOR = '#sub-app div[class*="box-header-"]'


async def _read_group_row_conversation_id(row_locator):
    """Read the numeric conversation identity exposed by a group row's React fiber."""
    if await row_locator.get_attribute('data-e2e') == 'conversation-item':
        return await saas_group_guard.read_row_id(row_locator)
    script = """(element) => {
        const valid = (value) => typeof value === 'string' && /^\\d{10,25}$/.test(value);
        let fiberKey = Object.keys(element || {}).find((key) => key.startsWith('__reactFiber'));
        let fiber = fiberKey && element[fiberKey];
        for (let level = 0; fiber && level <= 3; level += 1, fiber = fiber.return) {
            const saas = element.matches('[data-e2e="conversation-item"]');
            const conversation = saas ? fiber.memoizedProps?.conversation : fiber.memoizedProps?.header?.props?.conversation;
            if (saas && conversation && conversation.type !== 2) return null;
            const value = saas ? (conversation?.shortId ?? conversation?.id) : (conversation?.id ?? conversation?.shortId);
            if (valid(value)) return value;
        }
        return null;
    }"""
    try:
        value = await row_locator.evaluate(script)
    except Exception:
        return None
    return value if isinstance(value, str) and value.isdigit() and 10 <= len(value) <= 25 else None


async def _stable_single_screen_group_list(page, scrollable):
    """Return a stable visible group-list snapshot only when it fits one viewport.

    Group rows do not expose an identity that survives React virtualisation, and
    the observed UI does not reliably render an end marker.  A scrollable list
    therefore has no trustworthy completion proof.  The only supported shape is
    an already-rendered, non-overflowing list whose visible row names remain the
    same for two animation frames.
    """
    snapshot_script = """async (element) => {
        const visible = (node) => {
            const style = window.getComputedStyle(node);
            const rect = node.getBoundingClientRect();
            return style.display !== 'none' && style.visibility !== 'hidden'
                && rect.width > 0 && rect.height > 0;
        };
        await new Promise((resolve) => requestAnimationFrame(
            () => requestAnimationFrame(resolve)
        ));
        const rows = Array.from(document.querySelectorAll(
            '#sub-app li.semi-list-item'
        )).filter(visible).map((row) => {
            const name = row.querySelector('span[class*="item-header-name-"]');
            return name ? name.textContent.trim() : '';
        }).filter(Boolean);
        return {
            clientHeight: element.clientHeight,
            scrollHeight: element.scrollHeight,
            scrollTop: element.scrollTop,
            rows,
        };
    }"""
    try:
        first = await page.evaluate(
            "(element) => { element.scrollTop = 0; return element.scrollTop === 0; }",
            scrollable,
        )
        if first is not True:
            return None
        first = await page.evaluate(snapshot_script, scrollable)
        second = await page.evaluate(snapshot_script, scrollable)
    except Exception:
        return None
    if not isinstance(first, dict) or first != second:
        return None
    try:
        client_height = int(first.get("clientHeight") or 0)
        scroll_height = int(first.get("scrollHeight") or 0)
        scroll_top = int(first.get("scrollTop") or 0)
        rows = tuple(str(name).strip() for name in first.get("rows") or () if str(name).strip())
    except (TypeError, ValueError):
        return None
    if client_height <= 0 or scroll_top != 0 or scroll_height > client_height:
        return None
    return rows


async def _confirm_group_chat_header(page, expected_name):
    """Require the legacy chat header to name the exact group."""
    if await im_ui.is_saas_ui(page):
        return False  # SaaS selection requires the committed, ID-bound proof.
    try:
        await page.wait_for_function(
            """({ selector, expectedName }) => Array.from(document.querySelectorAll(selector))
                .some((node) => {
                    const style = window.getComputedStyle(node);
                    return style.display !== 'none' && style.visibility !== 'hidden'
                        && node.textContent.trim() === expectedName;
                })""",
            arg={"selector": _GROUP_HEADER_SELECTOR, "expectedName": expected_name},
            timeout=3000,
        )
        return True
    except Exception:
        return False


async def _verify_open_group_conversation(page, chat_input, bound_id):
    """Atomically prove a bound group is still the opened conversation.

    Context membership is corroborating evidence only: its list order does not
    identify the active conversation, but a present context must include the id.
    """
    if await im_ui.is_saas_ui(page):
        return await saas_group_guard.verify_open(page, chat_input, bound_id)
    try:
        anchor = await chat_input.element_handle() if chat_input is not None else None
        if anchor is None:
            for header in await page.locator(_GROUP_HEADER_SELECTOR).all():
                if await header.is_visible(timeout=800):
                    anchor = await header.element_handle()
                    break
        result = await page.evaluate("""({ anchor, boundId, headerSelector }) => {
          const valid = value => typeof value === 'string' && /^\\d{10,25}$/.test(value);
          const visible = node => { const s = getComputedStyle(node), r = node.getBoundingClientRect();
            return s.display !== 'none' && s.visibility !== 'hidden' && r.width > 0 && r.height > 0; };
          const fiberId = (node, levels) => { let key = Object.keys(node || {}).find(k => k.startsWith('__reactFiber'));
            let fiber = key && node[key]; for (let i=0; fiber && i <= levels; i++, fiber=fiber.return) {
              const c=fiber.memoizedProps?.header?.props?.conversation; const id=c?.id ?? c?.shortId; if(valid(id)) return id; } return null; };
          const rows = Array.from(document.querySelectorAll('#sub-app li.semi-list-item')).filter(visible);
          const active = rows.filter(row => Array.from(row.classList).some(name => name.startsWith('active-')));
          if (active.length !== 1) return {ok:false, reason:'active row count='+active.length};
          const row=active[0], rowId=fiberId(row, 3);
          if (rowId !== boundId) return {ok:false, reason:'active row id mismatch'};
          const name=row.querySelector('span[class*="item-header-name-"]')?.textContent?.trim();
          const headers=Array.from(document.querySelectorAll(headerSelector)).filter(visible);
          if (!name || !headers.some(header => header.textContent.trim() === name)) return {ok:false, reason:'header name mismatch'};
          let key=Object.keys(anchor || {}).find(k => k.startsWith('__reactFiber')), fiber=key && anchor[key], contextFound=false;
          for(let i=0; fiber && i < 20; i++, fiber=fiber.return) { const list=fiber.memoizedProps?.value?.checkboxState?.allList;
            if(Array.isArray(list)) { contextFound=true; const present=list.some(item => (item?.id === boundId || item?.shortId === boundId));
              return present ? {ok:true, reason:''} : {ok:false, reason:'context lacks bound id'}; } }
          return {ok:true, reason: contextFound ? '' : 'context unavailable'};
        }""", {"anchor": anchor, "boundId": str(bound_id), "headerSelector": _GROUP_HEADER_SELECTOR})
        return bool(result.get("ok")), str(result.get("reason") or "")
    except Exception as exc:
        return False, f"identity verification unavailable: {exc}"


async def _read_group_header_conversation_id(page, bound_id=None):
    """Read an opened header identity, or confirm bound-id context membership.

    ``allList`` is never indexed: when a bound id is supplied, it only proves
    that exact id is represented in the header's React context.
    """
    if await im_ui.is_saas_ui(page):
        if bound_id and (await saas_group_guard.verify_open(page, None, bound_id))[0]:
            return bound_id
        return None
    script = """({ element, boundId }) => { const valid = value => typeof value === 'string' && /^\\d{10,25}$/.test(value);
        let key = Object.keys(element || {}).find(key => key.startsWith('__reactFiber'));
        let fiber = key && element[key];
        for (let level = 0; fiber && level < 20; level += 1, fiber = fiber.return) {
          const props = fiber.memoizedProps || {};
          const c = props.conversation || props.header?.props?.conversation;
          const value = c?.id ?? c?.shortId; if (valid(value)) return value;
          const list = props.value?.checkboxState?.allList;
          if (Array.isArray(list) && boundId && list.some(item => item?.id === boundId || item?.shortId === boundId)) return boundId;
        } return null; }"""
    try:
        for header in await page.locator(_GROUP_HEADER_SELECTOR).all():
            if await header.is_visible(timeout=800):
                value = await page.evaluate(script, {"element": await header.element_handle(), "boundId": bound_id})
                if isinstance(value, str) and value.isdigit() and 10 <= len(value) <= 25:
                    return value
    except Exception:
        pass
    return None


async def _scan_bound_group_rows(page, scrollable, selector, account_name, config):
    """Exhaust a virtual group grid, retaining facts rather than recycled locators."""
    found = []
    seen_ids = set()
    deadline = asyncio.get_running_loop().time() + float(config["maxScanSeconds"])
    bottom_without_new = False
    while not bottom_without_new:
        if asyncio.get_running_loop().time() > deadline:
            raise FriendListIncompleteError(f"group_list_incomplete for {account_name}: group scan timed out")
        locator = page.locator(selector)
        rows = await locator.all()
        added = 0
        for row in rows:
            try:
                if not await row.is_visible(timeout=800):
                    continue
                if await row.get_attribute("data-e2e") == "conversation-item":
                    metadata = await saas_group_guard.read_row_metadata(row)
                    if metadata and metadata["type"] in {1, 3, 4, 17}:
                        continue
                    conversation_id = metadata.get("conversationId") if metadata and metadata["type"] == 2 else None
                    display_name = metadata.get("name", "") if metadata else ""
                else:
                    conversation_id = await _read_group_row_conversation_id(row)
                    display_name = await _extract_friend_display_name(row)
                if not conversation_id:
                    raise FriendListIncompleteError(
                        f"group_identity_unavailable for {account_name}: visible group row has no conversation id"
                    )
                if conversation_id not in seen_ids:
                    seen_ids.add(conversation_id)
                    found.append((conversation_id, display_name))
                    added += 1
            except FriendListIncompleteError:
                raise
            except Exception as exc:
                raise FriendListIncompleteError(
                    f"group_identity_unavailable for {account_name}: {exc}"
                ) from exc
        state = await page.evaluate("""async (element) => { element.scrollTop += Math.max(1, element.clientHeight);
            await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
            return {top:element.scrollTop, client:element.clientHeight, height:element.scrollHeight}; }""", scrollable)
        await asyncio.sleep(float(config.get("scrollDelaySeconds", 0)))
        bottom_without_new = bool(isinstance(state, dict) and state.get("top", 0) + state.get("client", 0) >= state.get("height", 0) - 1 and added == 0)
    return found


async def _click_bound_group_row_atomically(row_locator, bound_id):
    """Re-verify the row's conversation id and click its exact name span in one
    synchronous page task. No await separates the check from the click, so a
    React virtual list cannot recycle the row in between.

    Returns "clicked", or a short reason why nothing was clicked.
    """
    if await row_locator.get_attribute('data-e2e') == 'conversation-item':
        return await saas_group_guard.select_row(row_locator, bound_id)
    script = """(element, boundId) => {
        const valid = (value) => typeof value === 'string' && /^\\d{10,25}$/.test(value);
        const fiberKey = Object.keys(element || {}).find((key) => key.startsWith('__reactFiber'));
        let fiber = fiberKey && element[fiberKey];
        let current = null;
        for (let level = 0; fiber && level <= 3; level += 1, fiber = fiber.return) {
            const conversation = fiber.memoizedProps?.header?.props?.conversation;
            const value = conversation?.id ?? conversation?.shortId;
            if (valid(value)) { current = value; break; }
        }
        if (current === null) return 'id unreadable';
        if (current !== boundId) return 'row recycled';
        const names = element.querySelectorAll('span[class*="item-header-name-"]');
        if (names.length !== 1) return 'name control changed';
        const name = names[0];
        const box = name.getBoundingClientRect();
        const style = window.getComputedStyle(name);
        if (box.width <= 0 || box.height <= 0 || style.visibility === 'hidden' || style.display === 'none') {
            return 'name control hidden';
        }
        name.click();
        return 'clicked';
    }"""
    try:
        result = await row_locator.evaluate(script, bound_id)
    except Exception as exc:
        return f"click failed: {type(exc).__name__}"
    return result if isinstance(result, str) else "click failed"


async def _locate_bound_group_row(page, scrollable, selector, bound_id, account_name, config):
    """Reset and find the id on its current rendered screen, not by an old locator."""
    reset = await page.evaluate("""async (element) => { element.scrollTop = 0;
        await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
        return element.scrollTop === 0; }""", scrollable)
    if reset is not True:
        raise FriendListIncompleteError(f"group_list_incomplete for {account_name}: could not reset group list")
    deadline = asyncio.get_running_loop().time() + float(config["maxScanSeconds"])
    while asyncio.get_running_loop().time() <= deadline:
        for row in await page.locator(selector).all():
            if await row.is_visible(timeout=800) and await _read_group_row_conversation_id(row) == bound_id:
                return row
        state = await page.evaluate("""async (element) => { element.scrollTop += Math.max(1, element.clientHeight);
            await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
            return {top:element.scrollTop, client:element.clientHeight, height:element.scrollHeight}; }""", scrollable)
        await asyncio.sleep(float(config.get("scrollDelaySeconds", 0)))
        if isinstance(state, dict) and state.get("top", 0) + state.get("client", 0) >= state.get("height", 0) - 1:
            break
    raise FriendListUnavailableError(f"group_not_found for {account_name}: {bound_id}")


async def scroll_and_select_group_targets(page, account_name, targets, friend_scan_config=None, account=None, errors=None):
    """Select groups from 群消息 without changing the friend UID/index state."""
    group_targets = {}
    for original in targets:
        kind, visible = parse_chat_target(original)
        name_key = _normalize_target_name(visible)
        if kind == "group" and name_key:
            # Both accepted prefixes name one logical target.  Preserve the
            # first configuration spelling so it has exactly one send ledger.
            group_targets.setdefault(name_key, original)
    if not group_targets:
        return
    target_selectors = (
        '#sub-app li.semi-list-item:visible:has(span[class*="item-header-name-"])',
    )
    scrollable_selectors = ('#sub-app [role="grid"]', '#sub-app .ReactVirtualized__Grid', 'xpath=//*[@id="sub-app"]//ul/div')
    config = friend_scan_config or _normalize_friend_list_scan_config({})
    await _open_groups_tab(page, account_name)
    saas = await im_ui.is_saas_ui(page)
    if saas:
        target_selectors = (im_ui.SAAS_ROW_SELECTOR,)
        scrollable_selectors = im_ui.SAAS_SCROLL_SELECTORS
    try:
        active_selector, _ = await _wait_for_friend_list_ready(
            page, account_name, target_selectors, ('.LeftPanelEmptywrapper',), (),
            timeout_seconds=min(60, config["maxScanSeconds"]), empty_grace_seconds=0,
        )
    except (FriendListUnavailableError, FriendListEmptyError):
        # A group without a spark is still a valid empty/nonmatching result.
        return
    _, initial_scrollable = await _first_scrollable_friends_element(page, scrollable_selectors)
    if not initial_scrollable:
        raise FriendListIncompleteError(
            f"group_list_incomplete for {account_name}: could not reset group list to its start"
        )
    bound_targets = {
        configured: get_bound_group_conversation_id(account or {}, configured)
        for configured in group_targets.values()
    }
    bound_targets = {target: value for target, value in bound_targets.items() if value}
    if bound_targets:
        try:
            reset = await page.evaluate("(element) => { element.scrollTop = 0; return element.scrollTop === 0; }", initial_scrollable)
        except Exception:
            reset = False
        if reset is not True:
            raise FriendListIncompleteError(f"group_list_incomplete for {account_name}: could not reset group list")
        rows = await _scan_bound_group_rows(page, initial_scrollable, active_selector, account_name, config)
        scan_by_id = {row_id: name for row_id, name in rows}
        for configured, bound_id in bound_targets.items():
            current_name = scan_by_id.get(bound_id)
            if current_name is None:
                if errors is not None:
                    errors.append({
                        "target": configured,
                        "category": "group_not_found",
                        "reason": f"group_not_found for {account_name}: {configured}",
                    })
                    continue
                raise FriendListUnavailableError(f"group_not_found for {account_name}: {configured}")
            try:
                row = await _locate_bound_group_row(page, initial_scrollable, active_selector, bound_id, account_name, config)
            except FriendListUnavailableError as exc:
                # Seen during the identity scan but gone when relocating: the
                # list changed under us. Fail only this target.
                if errors is not None:
                    errors.append({"target": configured, "category": "group_not_found", "reason": str(exc)})
                    continue
                raise
            if await _read_group_row_conversation_id(row) != bound_id:
                if errors is not None:
                    errors.append({"target": configured, "category": "group_identity_unavailable", "reason": f"group_identity_unavailable for {account_name}: row changed"})
                    continue
                raise FriendListIncompleteError(f"group_identity_unavailable for {account_name}: row changed")
            # Virtual lists recycle rows between any two awaits, so the final id
            # check and the click happen in one synchronous page-side step.
            click_result = await _click_bound_group_row_atomically(row, bound_id)
            if click_result != "clicked":
                reason = f"group_identity_unavailable for {account_name}: {click_result} before click"
                if errors is not None:
                    errors.append({"target": configured, "category": "group_identity_unavailable", "reason": reason})
                    continue
                raise FriendListIncompleteError(reason)
            if saas:
                # Use the same title/identity rule as the final Enter guard.
                # Do not fall back to the legacy proof if the shell disappears.
                verified, verify_reason = await saas_group_guard.verify_open(
                    page, None, bound_id, expected_name=current_name)
            else:
                if not await _confirm_group_chat_header(page, current_name):
                    if errors is not None:
                        errors.append({"target": configured, "category": "group_identity_unavailable", "reason": f"group_identity_unavailable for {account_name}: chat header did not confirm target {configured}"})
                        continue
                    raise FriendListIncompleteError(f"group_list_incomplete for {account_name}: chat header did not confirm target {configured}")
                header_id = await _read_group_header_conversation_id(page, bound_id)
                if header_id is not None and header_id != bound_id:
                    if errors is not None:
                        errors.append({"target": configured, "category": "group_identity_unavailable", "reason": f"group_identity_unavailable for {account_name}: opened chat id changed"})
                        continue
                    raise FriendListIncompleteError(f"group_identity_unavailable for {account_name}: opened chat id changed")
                verified, verify_reason = await _verify_open_group_conversation(page, None, bound_id)
            if not verified:
                reason = f"group_identity_unavailable for {account_name}: {verify_reason}"
                if errors is not None:
                    errors.append({"target": configured, "category": "group_identity_unavailable", "reason": reason})
                    continue
                raise FriendListIncompleteError(reason)
            _persist_group_target_rename_notice(account or {}, configured, current_name)
            yield configured
        # Unbound targets below retain their legacy, single-screen behavior.
        group_targets = {key: value for key, value in group_targets.items() if value not in bound_targets}
        if not group_targets:
            return
        try:
            await page.evaluate("(element) => { element.scrollTop = 0; return element.scrollTop === 0; }", initial_scrollable)
        except Exception:
            pass
    if saas:
        raise FriendListIncompleteError('group_identity_unavailable: 新版群聊必须具有已保存的会话绑定')
    snapshot = await _stable_single_screen_group_list(page, initial_scrollable)
    if snapshot is None:
        raise FriendListIncompleteError(
            f"group_list_incomplete for {account_name}: group list is not a stable single-screen list"
        )
    snapshot_keys = [_normalize_target_name(name) for name in snapshot]
    for name_key, configured in group_targets.items():
        if snapshot_keys.count(name_key) > 1:
            raise FriendListIncompleteError(
                f"group_list_incomplete for {account_name}: ambiguous group name={configured}"
            )

    # Re-read after the stability proof.  A virtualized row's Locator is not an
    # identity: React may recycle it into a different conversation between the
    # snapshot and the click.
    second_snapshot = await _stable_single_screen_group_list(page, initial_scrollable)
    if second_snapshot != snapshot:
        raise FriendListIncompleteError(
            f"group_list_incomplete for {account_name}: group list changed before selection"
        )
    _, locator = await _first_non_empty_locator(page, (active_selector,) + target_selectors)
    elements = await locator.all() if locator else []
    for name_key, configured in group_targets.items():
        matching = []
        for element in elements:
            try:
                if not await element.is_visible(timeout=800):
                    continue
                record = await _extract_friend_record(element)
            except Exception:
                continue
            if record and record.get("normalizedName") == name_key:
                matching.append((element, record))
        if len(matching) != snapshot_keys.count(name_key):
            raise FriendListIncompleteError(
                f"group_list_incomplete for {account_name}: target {configured} changed before selection"
            )
        if not matching:
            continue
        element, record = matching[0]
        name_locator = element.get_by_text(record["visibleName"], exact=True)
        try:
            if await name_locator.count() != 1 or not await name_locator.is_visible(timeout=800):
                raise FriendListIncompleteError(
                    f"group_list_incomplete for {account_name}: target {configured} name control changed before selection"
                )
            await name_locator.click()
        except FriendListIncompleteError:
            raise
        except Exception as exc:
            raise FriendListIncompleteError(
                f"group_list_incomplete for {account_name}: could not click target {configured}: {exc}"
            ) from exc
        if not await _confirm_group_chat_header(page, record["visibleName"]):
            raise FriendListIncompleteError(
                f"group_list_incomplete for {account_name}: chat header did not confirm target {configured}"
            )
        logger.info("Account %s selected target group %s", account_name, configured)
        yield configured


async def _reopen_friend_chat_page(page, account_name):
    logger.warning(
        "Account %s friend list did not become visible within 60s; reopening chat page once",
        account_name,
    )
    await _dismiss_non_login_dialogs(page, account_name, "before_reopen_chat_page")
    # One navigation path is sufficient; a preceding reload initializes the
    # same chat twice and adds another failure/timeout opportunity.
    await _navigate_with_retries(
        "reopen chat page after friend list wait",
        page.goto,
        retries=2,
        delay=5,
        url=CREATOR_CHAT_URL,
    )
    await asyncio.sleep(3)
    await ensure_not_login_required(page, account_name, "reopen_chat_page")
    await _dismiss_non_login_dialogs(page, account_name, "after_reopen_chat_page")


async def _wait_for_friend_list_ready(
    page,
    account_name,
    target_selectors,
    no_more_selectors,
    loading_selectors,
    timeout_seconds=120,
    empty_grace_seconds=45,
):
    started_at = asyncio.get_running_loop().time()
    last_loading_seen_at = None
    last_dialog_dismissed_at = None
    empty_marker_since = None
    while True:
        dismissed_count = await _dismiss_non_login_dialogs(page, account_name, "friend_list_ready")
        if dismissed_count:
            last_dialog_dismissed_at = asyncio.get_running_loop().time()

        selector, locator = await _first_non_empty_locator(page, target_selectors)
        if locator:
            logger.debug("Account %s friend list ready via selector %s", account_name, selector)
            return selector, locator

        is_login_required, login_detail = await _page_has_login_required_prompt(page)
        if is_login_required:
            raise RuntimeError(f"login_required at friend_list for {account_name}: {login_detail}")

        no_more_selector = await _selector_visible(page, no_more_selectors)
        if no_more_selector:
            if empty_marker_since is None:
                empty_marker_since = asyncio.get_running_loop().time()
            # The end/empty marker must stay visible for the whole grace window
            # before the list is accepted as empty; a marker that flickers and
            # is then replaced by rows is hydration, not an empty list.
            if asyncio.get_running_loop().time() - empty_marker_since > empty_grace_seconds:
                raise FriendListEmptyError(
                    f"friend_list_empty for {account_name}: no friend entries visible; "
                    f"empty/end selector {no_more_selector} stayed visible for "
                    f"{empty_grace_seconds}s"
                )
            elapsed = asyncio.get_running_loop().time() - started_at
            logger.debug(
                "Account %s saw empty/end selector %s after %.1fs; waiting within grace window",
                account_name,
                no_more_selector,
                elapsed,
            )
        else:
            empty_marker_since = None

        loading_selector = await _selector_visible(page, loading_selectors)
        if loading_selector:
            last_loading_seen_at = asyncio.get_running_loop().time()
            logger.debug("Account %s waiting for friend list loading selector %s", account_name, loading_selector)

        elapsed = asyncio.get_running_loop().time() - started_at
        if elapsed > timeout_seconds:
            loading_note = ""
            if last_loading_seen_at:
                loading_note = f"; loading was visible {elapsed - last_loading_seen_at:.1f}s ago"
            if last_dialog_dismissed_at:
                loading_note += f"; dialog was dismissed {elapsed - (last_dialog_dismissed_at - started_at):.1f}s ago"
            raise FriendListUnavailableError(
                f"friend_list_unavailable for {account_name}: no friend entries became visible "
                f"within {timeout_seconds}s{loading_note}"
            )

        await asyncio.sleep(1)


async def _extract_friend_display_name(element):
    name_selectors = (
        '.conversationConversationItemtitle',
        """xpath=.//span[contains(@class, "item-header-name-")]""",
        """xpath=.//*[contains(@class, "item-header-name-")]""",
    )
    for selector in name_selectors:
        locator = element.locator(selector).first
        try:
            if await locator.count() > 0:
                text = (await locator.inner_text(timeout=1000)).strip()
                if text:
                    return text
        except Exception:
            continue

    # A chat row also renders the last message and its timestamp, so the row's
    # first text line is not the nickname. Without a nickname node this row is
    # not a friend entry, and guessing here wrote "16:23" into the send index.
    return ""


async def _extract_friend_stable_keys(element):
    stable_keys = set()
    attrs = (
        "data-e2e",
        "data-id",
        "data-user-id",
        "data-conversation-id",
        "data-sec-uid",
        "href",
        "aria-label",
        "title",
    )
    for attr in attrs:
        try:
            value = await element.get_attribute(attr)
        except Exception:
            value = None
        if value:
            stable_keys.add(f"{attr}:{str(value).strip()[:240]}")

    try:
        links = await element.locator("xpath=.//a[@href]").all()
    except Exception:
        links = []
    for link in links[:3]:
        try:
            href = await link.get_attribute("href")
        except Exception:
            href = None
        if href:
            stable_keys.add(f"href:{str(href).strip()[:240]}")

    return sorted(stable_keys)


async def _extract_friend_record(element):
    if await element.get_attribute('data-e2e') == 'conversation-item':
        # The SaaS 全部 filter includes groups. Never mix their names into the
        # friend index; unknown row types are unreadable, not guessed friends.
        snapshot = await saas_group_guard.read_row_metadata(element)
        if not snapshot or snapshot.get("type") != 1:
            return None
        display_name = snapshot["name"]
    else:
        display_name = await _extract_friend_display_name(element)
    normalized_name = _scan_key(display_name)
    if not normalized_name:
        return None
    return {
        "visibleName": display_name,
        "normalizedName": normalized_name,
        "stableKeys": await _extract_friend_stable_keys(element),
    }


async def _first_scrollable_friends_element(page, selectors):
    # Douyin renders zero-height grids next to the real list, so taking the
    # first match made every scroll a no-op; the shared probe skips those.
    return await first_scrollable_element(page, selectors)


def _friend_selection_failure_category(user, reason):
    if reason in {'friend_binding_unavailable', 'friend_binding_incomplete'}:
        return 'friend_binding_unavailable'
    # These results are returned before selecting any conversation. A broken
    # or mixed page, unreadable selection, or timeout is still account-wide.
    if user.get('_unified_ticket') and reason in {
        'friend_row_identity_mismatch', 'friend_row_name_mismatch',
        'friend_identity_ambiguous', 'friend_conversation_type_mismatch',
    }:
        return 'friend_identity_mismatch'
    return None


async def _scan_delivery_targets(page, user, account_name, targets,
                                 friend_scan_config=None, **kwargs):
    """Keep final-fallback first attempts ahead of 8101 retries across tabs.

    Partition after shuffling, not before: both tiers retain their own random
    order, and a rejected group cannot jump ahead of a new friend merely because
    the existing list scanner visits the group tab first. Reuse the same page.
    """
    from core import refusal_retry
    batches = [targets]
    if _is_fallback_run():
        now = datetime.now(_schedule_timezone())
        retry_targets = [t for t in targets
                         if refusal_retry.explicit_retryable_rejection(user, t, now)
                         and not refusal_retry.rejection_precedes_today(user, t, now)]
        normal_targets = [t for t in targets if t not in retry_targets]
        if normal_targets and retry_targets:
            batches = [normal_targets, retry_targets]
    for batch in batches:
        async for target in scroll_and_select_user(
                page, user, account_name, batch, friend_scan_config, **kwargs):
            yield target


async def scroll_and_select_user(
    page,
    user,
    account_name,
    targets,
    friend_scan_config=None,
    index_targets=None,
    uid_collector=None,
    group_scan_errors=None,
    failed_selection_targets=None,
):
    # Keep the legacy string configuration intact: plain strings are friends;
    # only the explicit ``群聊：`` prefix enters the group namespace.  Run that
    # namespace separately so identical friend/group display names cannot cross
    # select or share the friend identity index.
    group_targets = _dedupe_group_target_aliases(
        [target for target in targets if parse_chat_target(target)[0] == "group"]
    )
    if group_targets:
        group_args = (page, account_name, group_targets, friend_scan_config, user)
        yielded_group_targets = set()
        try:
            group_generator = scroll_and_select_group_targets(
                *group_args,
                **({"errors": group_scan_errors} if group_scan_errors is not None else {}),
            )
            async for target_name in group_generator:
                yielded_group_targets.add(target_name)
                yield target_name
        except (FriendListUnavailableError, FriendListIncompleteError) as exc:
            category = (
                "friend_list_unavailable"
                if isinstance(exc, FriendListUnavailableError)
                else "friend_list_incomplete"
            )
            logger.warning(
                "Account %s group target scan failed category=%s: %s; continuing friend scan",
                account_name,
                category,
                exc,
            )
            if group_scan_errors is not None:
                group_scan_errors.extend(
                    {
                        "target": target_name,
                        "category": category,
                        "reason": str(exc),
                    }
                    for target_name in group_targets
                    if target_name not in yielded_group_targets
                )
    friend_targets = [target for target in targets if parse_chat_target(target)[0] == "friend"]
    # Do not replace the legacy all-friend list: rename reconciliation below
    # deliberately mutates that caller-owned list.  A mixed list gets an
    # isolated friend-only working copy after its groups have been selected.
    if group_targets:
        targets = friend_targets
    if index_targets is not None and group_targets:
        index_targets = [
            target for target in index_targets if parse_chat_target(target)[0] == "friend"
        ]
    if not friend_targets:
        return
    friends_tab_selector = 'xpath=//*[@id="sub-app"]/div/div/div[1]/div[2]'
    target_selectors = (
        im_ui.SAAS_ROW_SELECTOR,
        '#sub-app li[role="listitem"]:has([class*="item-header-name-"])',
        '#sub-app li.semi-list-item:has([class*="item-header-name-"])',
        'xpath=//*[@id="sub-app"]/div/div[1]/div[2]/div[2]'
        '//div[contains(@class, "semi-list-item-body")]',
        'xpath=//*[@id="sub-app"]//div[contains(@class, "semi-list-item-body") and .//span[contains(@class, "item-header-name-")]]',
        'xpath=//*[@id="sub-app"]//li[.//span[contains(@class, "item-header-name-")]]',
    )
    scrollable_friends_selectors = im_ui.SAAS_SCROLL_SELECTORS + (
        '#sub-app [role="grid"]',
        '#sub-app .ReactVirtualized__Grid',
        'xpath=//*[@id="sub-app"]/div/div[1]/div[2]/div[2]/div/div/div[3]/div/div/div/ul/div',
        'xpath=//*[@id="sub-app"]//ul/div',
        'xpath=//*[@id="sub-app"]//div[contains(@class, "semi-list")]//ul/..',
    )
    no_more_selectors = (
        'xpath=//div[contains(@class, "no-more-tip-ftdJnu")]',
        'xpath=//*[@id="sub-app"]//*[contains(text(), "没有更多") or contains(text(), "暂无")]',
        # SaaS empty panel (verified in the bundle: LeftPanelEmptywrapper),
        # rendered when the filtered conversation list is genuinely empty.
        '.LeftPanelEmptywrapper',
    )
    loading_selectors = (
        'xpath=//div[contains(@class, "semi-spin")]',
        'xpath=//*[@id="sub-app"]//*[contains(@class, "loading") or contains(@class, "Loading")]',
    )
    friend_scan_config = friend_scan_config or _normalize_friend_list_scan_config({})
    max_scan_seconds = friend_scan_config["maxScanSeconds"]
    idle_scan_seconds = friend_scan_config["idleScanSeconds"]
    scroll_step_px = friend_scan_config["scrollStepPx"]
    scroll_delay_seconds = friend_scan_config["scrollDelaySeconds"]
    ready_timeout_seconds = 90
    empty_grace_seconds = 45

    ready_errors = []
    active_target_selector = ""
    friend_list_empty = False
    for ready_attempt in range(2):
        logger.debug("Account %s is opening the friends tab attempt=%s", account_name, ready_attempt + 1)
        await _open_friends_tab(page, account_name, friends_tab_selector, target_selectors)

        try:
            active_target_selector, _ = await _wait_for_friend_list_ready(
                page,
                account_name,
                target_selectors,
                no_more_selectors,
                loading_selectors,
                timeout_seconds=ready_timeout_seconds,
                empty_grace_seconds=empty_grace_seconds,
            )
            break
        except FriendListEmptyError as exc:
            # The page persisted an end/empty marker: the list is a complete
            # read with no rows, so reloading the chat page cannot change it.
            logger.info("Account %s friend list proved empty: %s", account_name, exc)
            friend_list_empty = True
            break
        except FriendListUnavailableError as exc:
            ready_errors.append(str(exc))
            if ready_attempt == 0:
                await _reopen_friend_chat_page(page, account_name)
                continue
            raise FriendListUnavailableError(
                f"friend_list_unavailable for {account_name}: no friend entries after "
                f"two {ready_timeout_seconds}s waits; first={ready_errors[0]}; second={ready_errors[-1]}"
            ) from exc

    await asyncio.sleep(2)

    normalized_targets = _build_normalized_target_map(targets)
    target_order = _normalized_target_order(targets)
    normalized_index_targets = _build_normalized_target_map(index_targets or targets)
    found_usernames = set()
    remaining_targets = set(normalized_targets)
    missing_delivery_targets = set()
    remaining_index_targets = set(normalized_index_targets)
    friend_index = {}
    scan_started_at = asyncio.get_running_loop().time()
    last_new_friend_at = scan_started_at
    logger.debug(
        "Account %s friend list scan config maxScanSeconds=%s idleScanSeconds=%s scrollStepPx=%s scrollDelaySeconds=%s readyTimeoutSeconds=%s emptyGraceSeconds=%s",
        account_name,
        max_scan_seconds,
        idle_scan_seconds,
        scroll_step_px,
        scroll_delay_seconds,
        ready_timeout_seconds,
        empty_grace_seconds,
    )

    def missing_target_names():
        return sorted(
            normalized_targets[item]
            for item in (remaining_targets | missing_delivery_targets)
        )

    def missing_index_target_names():
        return sorted(normalized_index_targets[item] for item in remaining_index_targets)

    def apply_target_rename(old_name, new_name):
        """Point this scan (and the caller's lists) at a followed rename."""
        old_key = _scan_key(old_name)
        new_key = _scan_key(new_name)
        if not old_key or not new_key or old_key == new_key:
            return
        lists = [targets]
        if index_targets is not None and index_targets is not targets:
            lists.append(index_targets)
        user_targets = user.get("targets")
        if isinstance(user_targets, list) and all(
            user_targets is not item for item in lists
        ):
            lists.append(user_targets)
        for items in lists:
            for position, item in enumerate(items):
                if isinstance(item, str) and _scan_key(item) == old_key:
                    items[position] = new_name
        for mapping, remaining in (
            (normalized_targets, remaining_targets),
            (normalized_index_targets, remaining_index_targets),
        ):
            if old_key not in mapping:
                continue
            mapping.pop(old_key, None)
            mapping[new_key] = new_name
            was_pending = old_key in remaining or (
                mapping is normalized_targets and old_key in missing_delivery_targets
            )
            remaining.discard(old_key)
            if mapping is normalized_targets:
                missing_delivery_targets.discard(old_key)
            if was_pending and not (
                mapping is normalized_index_targets and new_key in found_usernames
            ):
                remaining.add(new_key)
        target_order[:] = [new_key if item == old_key else item for item in target_order]

    uid_state = {"version": -1}

    def follow_uid_renames(*, scan_complete=False, final=False):
        """Reconcile targets with the uids the page reported so far."""
        if uid_collector is None:
            return
        if not final and uid_collector.version == uid_state["version"]:
            return
        uid_state["version"] = uid_collector.version
        entries = uid_collector.entries()
        if not entries and not final:
            return
        try:
            result = friend_identity.persist_identity_scan(
                user,
                entries,
                scan_complete=scan_complete,
                scanned_names=sorted(found_usernames),
                allow_partial_rename=True,
                max_follow_per_day=1,
            )
        except Exception:
            logger.warning(
                "Account %s friend uid reconcile failed; continuing by nickname",
                account_name,
                exc_info=True,
            )
            return
        for item in (result or {}).get("renamed") or []:
            apply_target_rename(item["oldName"], item["newName"])
            logger.info(
                "Account %s follows renamed target %s -> %s for this run",
                account_name,
                item["oldName"],
                item["newName"],
            )

    async def persist_index(scan_complete, *, reached_end=False):
        _persist_friend_index(
            user,
            friend_index,
            datetime.now(timezone.utc).isoformat(timespec="seconds"),
            scan_complete=scan_complete,
            missing_targets=missing_index_target_names(),
        )
        if uid_collector is not None:
            await uid_collector.drain(timeout=3)
            # Only a scan that reached the list end may conclude "missing";
            # stopping once every target was found is not a full list read.
            follow_uid_renames(scan_complete=reached_end, final=True)

    async def reset_friend_list_scroll():
        _, scrollable_element = await _run_friend_scan_stage(
            "friend_list_find_scroll_container",
            _first_scrollable_friends_element(page, scrollable_friends_selectors),
            scan_started_at=scan_started_at,
            max_scan_seconds=max_scan_seconds,
        )
        if not scrollable_element:
            return False
        await _run_friend_scan_stage(
            "friend_list_scroll_reset",
            page.evaluate(
                "(element) => { element.scrollTop = 0; }",
                scrollable_element,
            ),
            scan_started_at=scan_started_at,
            max_scan_seconds=max_scan_seconds,
        )
        await asyncio.sleep(min(scroll_delay_seconds, 1))
        return True

    if friend_list_empty:
        # The empty marker persisted through its grace window: the list is a
        # complete read with no rows. Every remaining target is missing, but
        # this is not a page failure and must not pause the account.
        missing_delivery_targets.update(remaining_targets)
        remaining_targets.clear()
        await persist_index(True, reached_end=True)
        logger.info(
            "Account %s friend list is empty; skipping %s remaining delivery targets",
            account_name,
            len(missing_delivery_targets),
        )
        return

    await reset_friend_list_scroll()

    if uid_collector is not None:
        # The friends tab load already triggered the page's own user_detail
        # request; use it to follow renames before selecting anyone by name.
        await uid_collector.drain(timeout=3)

    while True:
        follow_uid_renames()
        now_monotonic = asyncio.get_running_loop().time()
        if now_monotonic - scan_started_at > max_scan_seconds:
            await persist_index(False)
            logger.warning(
                "Account %s friend list scan timed out after %ss. Missing delivery targets: %s; missing indexed targets=%s; scannedFriends=%s",
                account_name,
                max_scan_seconds,
                missing_target_names(),
                missing_index_target_names(),
                len(found_usernames),
            )
            raise FriendListIncompleteError(
                f"friend_list_incomplete for {account_name}: scan timed out after {max_scan_seconds}s; "
                f"missingTargets={missing_target_names()}; scannedFriends={len(found_usernames)}"
            )

        await _dismiss_non_login_dialogs(page, account_name, "friend_list_scan")
        selector, target_locator = await _first_non_empty_locator(page, (active_target_selector,) + tuple(target_selectors))
        if not target_locator:
            try:
                active_target_selector, _ = await _wait_for_friend_list_ready(
                    page,
                    account_name,
                    target_selectors,
                    no_more_selectors,
                    loading_selectors,
                    timeout_seconds=30,
                    empty_grace_seconds=15,
                )
            except FriendListEmptyError:
                # Rows vanished and the empty marker persisted: the filtered
                # list is now a complete empty read, so stop scanning.
                logger.info("Account %s friend list became empty mid-scan", account_name)
                friend_list_empty = True
                break
            continue
        target_elements = await _run_friend_scan_stage(
            "friend_list_read_rows",
            target_locator.all(),
            scan_started_at=scan_started_at,
            max_scan_seconds=max_scan_seconds,
        )
        clicked_delivery_target = False
        seen_rows_this_pass = set()
        next_target_key = next(
            (item for item in target_order if item in remaining_targets),
            None,
        )

        for element in target_elements:
            friend_record = await _run_friend_scan_stage(
                "friend_list_extract_row",
                _extract_friend_record(element),
                scan_started_at=scan_started_at,
                max_scan_seconds=max_scan_seconds,
            )
            if not friend_record:
                continue

            target_name = friend_record["visibleName"]
            normalized_target_name = friend_record["normalizedName"]
            if not normalized_target_name:
                continue

            if normalized_target_name not in found_usernames:
                found_usernames.add(normalized_target_name)
                friend_index[normalized_target_name] = friend_record
                remaining_index_targets.discard(normalized_target_name)
                last_new_friend_at = asyncio.get_running_loop().time()
                logger.debug("Account %s found friend entry %s", account_name, target_name)

            matched_target_name = normalized_targets.get(normalized_target_name)
            if matched_target_name and normalized_target_name in remaining_targets:
                if normalized_target_name != next_target_key:
                    seen_rows_this_pass.add(normalized_target_name)
                    continue
                action_report_gate.begin_target()
                if parse_chat_target(matched_target_name)[0] == "group":
                    # Groups keep the previous name-based selection; their chat
                    # identity is checked after opening (bound group id), not here.
                    await element.click()
                elif not friend_chat_guard.guard_enabled():
                    await element.click()
                else:
                    selected, reason = await _run_browser_stage("select_friend_identity", friend_chat_guard.select_friend(
                        page, element, user, matched_target_name))
                    target_failure = _friend_selection_failure_category(user, reason) if not selected else None
                    if target_failure:
                        # The guard denied selection before clicking this row.
                        # Record only this recipient; do not stop or replay its peers.
                        logger.warning(
                            "Account %s skipped target %s: %s", account_name, matched_target_name, reason)
                        _persist_browser_send_failure(
                            user, matched_target_name, "", target_failure, reason,
                            datetime.now(timezone.utc).isoformat(timespec="seconds"))
                        if failed_selection_targets is not None:
                            failed_selection_targets.add(matched_target_name)
                        remaining_targets.discard(normalized_target_name)
                        remaining_index_targets.discard(normalized_target_name)
                        next_target_key = next(
                            (item for item in target_order if item in remaining_targets), None)
                        if next_target_key and next_target_key in seen_rows_this_pass:
                            clicked_delivery_target = True  # restart for an earlier visible row
                            break
                        continue
                    if not selected:
                        raise friend_chat_guard.FriendIdentityError('friend_identity_unavailable: ' + reason)
                logger.info("Account %s selected target friend %s", account_name, target_name)
                if matched_target_name != target_name:
                    logger.info(
                        "Account %s normalized target %r matched visible friend %r",
                        account_name,
                        matched_target_name,
                        target_name,
                    )
                scan_paused_at = asyncio.get_running_loop().time()
                yield matched_target_name
                scan_resumed_at = asyncio.get_running_loop().time()
                scan_pause_seconds = max(0, scan_resumed_at - scan_paused_at)
                if scan_pause_seconds:
                    scan_started_at += scan_pause_seconds
                    last_new_friend_at += scan_pause_seconds
                    logger.debug(
                        "Account %s paused friend list scan timer for %.1fs while delivering %s",
                        account_name,
                        scan_pause_seconds,
                        matched_target_name,
                    )

                remaining_targets.discard(normalized_target_name)
                clicked_delivery_target = True
                if not remaining_targets and not remaining_index_targets:
                    logger.info("Account %s found all delivery and indexed target friends", account_name)
                    await persist_index(True)
                    return
                break
        if clicked_delivery_target:
            if remaining_targets:
                await reset_friend_list_scroll()
            continue

        if friend_list_empty:
            break

        if not remaining_targets and not remaining_index_targets:
            logger.info("Account %s found all delivery and indexed target friends", account_name)
            await persist_index(True)
            return

        else:
            if await _selector_visible(page, no_more_selectors):
                if next_target_key:
                    missing_delivery_targets.add(next_target_key)
                    remaining_targets.discard(next_target_key)
                    logger.warning(
                        "Account %s could not find target %s; continuing with remaining targets",
                        account_name,
                        normalized_targets.get(next_target_key, next_target_key),
                    )
                    if remaining_targets:
                        await reset_friend_list_scroll()
                        continue
                await persist_index(True, reached_end=True)
                if remaining_targets:
                    # A rename followed from the final uid data re-queued a
                    # target under its new nickname; go back and select it.
                    await reset_friend_list_scroll()
                    continue
                logger.warning(
                    "Account %s reached the end of the friend list. Missing delivery targets: %s; missing indexed targets=%s",
                    account_name,
                    missing_target_names(),
                    missing_index_target_names(),
                )
                return

            now_monotonic = asyncio.get_running_loop().time()
            if found_usernames and now_monotonic - last_new_friend_at > idle_scan_seconds:
                if next_target_key:
                    missing_delivery_targets.add(next_target_key)
                    remaining_targets.discard(next_target_key)
                    logger.warning(
                        "Account %s did not find target %s before idle timeout; continuing",
                        account_name,
                        normalized_targets.get(next_target_key, next_target_key),
                    )
                    if remaining_targets:
                        last_new_friend_at = now_monotonic
                        await reset_friend_list_scroll()
                        continue
                await persist_index(False)
                logger.warning(
                    "Account %s friend list scan made no progress for %ss. Missing delivery targets: %s; missing indexed targets=%s; scannedFriends=%s",
                    account_name,
                    idle_scan_seconds,
                    missing_target_names(),
                    missing_index_target_names(),
                    len(found_usernames),
                )
                raise FriendListIncompleteError(
                    f"friend_list_incomplete for {account_name}: no new friends for {idle_scan_seconds}s; "
                    f"missingTargets={missing_target_names()}; scannedFriends={len(found_usernames)}"
                )

            if await _selector_visible(page, loading_selectors):
                logger.debug("Account %s is waiting for more friends to load", account_name)
                await asyncio.sleep(scroll_delay_seconds)

            scrollable_selector, scrollable_element = await _run_friend_scan_stage(
                "friend_list_find_scroll_container",
                _first_scrollable_friends_element(page, scrollable_friends_selectors),
                scan_started_at=scan_started_at,
                max_scan_seconds=max_scan_seconds,
            )
            if not scrollable_element:
                raise FriendListUnavailableError(
                    f"friend_list_unavailable for {account_name}: could not find the friend list scroll container"
                )

            logger.debug("Account %s scrolls friend list via selector %s", account_name, scrollable_selector)
            await _run_friend_scan_stage(
                "friend_list_scroll",
                page.evaluate(f"(element) => element.scrollTop += {scroll_step_px}", scrollable_element),
                scan_started_at=scan_started_at,
                max_scan_seconds=max_scan_seconds,
            )
            await asyncio.sleep(scroll_delay_seconds)


def _is_manual_run():
    return os.getenv("SPARKFLOW_MANUAL_RUN") == "1"


def _is_fallback_run():
    return os.getenv("SPARKFLOW_FALLBACK_PHASE") == "1"


def _schedule_timezone(config=None):
    scoped_config = config or current_message_config() or {}
    timezone_name = (
        str(scoped_config.get("scheduleTimezone") or "").strip()
        or str(os.getenv("SPARKFLOW_TIMEZONE") or "").strip()
        or str(os.getenv("TZ") or "").strip()
        or "Asia/Shanghai"
    )
    try:
        return ZoneInfo(timezone_name)
    except Exception:
        if timezone_name == "Asia/Shanghai":
            logger.warning("Falling back to fixed UTC+8 because %r is unavailable", timezone_name)
            return timezone(timedelta(hours=8), name="Asia/Shanghai")
        logger.warning("Falling back to system timezone because %r is unavailable", timezone_name)
        return datetime.now().astimezone().tzinfo


def _normalize_send_window(config):
    raw = config.get("dailySendWindow", {}) or {}
    raw_end_time = str(raw.get("endTime") or "")
    end_minutes = None
    if raw_end_time:
        if re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d|24:00", raw_end_time):
            end_minutes = 24 * 60 if raw_end_time == "24:00" else sum(
                value * multiplier for value, multiplier in zip(map(int, raw_end_time.split(":")), (60, 1))
            )
        else:
            end_minutes = -1
    else:
        try:
            end_minutes = int(raw.get("endHour", 18)) * 60
        except (TypeError, ValueError, OverflowError):
            end_minutes = -1
    try:
        start_hour = int(raw.get("startHour", 10))
    except (TypeError, ValueError, OverflowError):
        start_hour = -1
    try:
        interval = max(1, int(raw.get("scheduleIntervalMinutes", 10)))
        interval_valid = True
    except (TypeError, ValueError, OverflowError):
        interval, interval_valid = 1, False
    normalized = {
        "enabled": bool(raw.get("enabled", False)),
        "startHour": start_hour,
        "endHour": end_minutes // 60 if end_minutes >= 0 else -1,
        "endMinute": end_minutes % 60 if end_minutes >= 0 else -1,
        "endTime": raw_end_time or f"{end_minutes // 60:02d}:{end_minutes % 60:02d}",
        "scheduleIntervalMinutes": interval,
    }
    if not interval_valid:
        normalized["enabled"] = False
    exact_time = str(raw.get("exactTime") or "")
    if re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", exact_time):
        normalized["exactTime"] = exact_time
    spread_start = str(raw.get('spreadStart') or '')
    if spread_start:
        if (re.fullmatch(r'(?:[01]\d|2[0-3]):[0-5]\d', spread_start)
                and personal_streak._end_minutes(spread_start) < end_minutes):
            normalized['spreadStart'] = spread_start
        else:
            normalized['enabled'] = False
    if normalized["startHour"] < 0 or normalized["startHour"] > 23:
        normalized["enabled"] = False
    if end_minutes < 1 or end_minutes > 24 * 60:
        normalized["enabled"] = False
    if end_minutes <= normalized["startHour"] * 60:
        normalized["enabled"] = False
    if bool(raw.get("enabled", False)) and not normalized["enabled"]:
        logger.warning("Invalid dailySendWindow=%s, disabling windowed sending for this run", raw)
        normalized["invalid"] = True
    return normalized


def _account_identity(user):
    return str(user.get("unique_id") or user.get("username") or "unknown").strip()


def _parse_sent_at(raw_value, local_tz):
    return parse_sent_at(raw_value, local_tz)


def _manual_run_failed_only():
    return _is_manual_run() and os.getenv("SPARKFLOW_MANUAL_FAILED_ONLY") == "1"


def _manual_run_unsent_only():
    return _is_manual_run() and os.getenv("SPARKFLOW_MANUAL_UNSENT_ONLY") == "1"


def _requested_account_refs():
    raw = os.getenv("SPARKFLOW_ACCOUNT_REFS")
    if raw is None:
        return None
    return {item.strip() for item in raw.split(",") if item.strip()}


def _unsent_retry_max_attempts():
    raw_value = str(os.getenv("SPARKFLOW_UNSENT_RETRY_MAX_ATTEMPTS") or "3").strip()
    try:
        return max(1, int(raw_value))
    except ValueError:
        logger.warning("Invalid SPARKFLOW_UNSENT_RETRY_MAX_ATTEMPTS=%r, using 3", raw_value)
        return 3


def _target_sent_today(user, target_name, now):
    if target_is_strong_confirmed_today(user, target_name, now):
        return True
    # A receipt-only attempt was accepted by the server even though the page did
    # not corroborate it. It is not a strong confirmation for reporting, but every
    # send and resend path must treat it as already handled today, otherwise the
    # same message would be delivered twice.
    history = streak_state.history_entry(user, target_name, now.tzinfo)
    sent_at = _parse_sent_at(history.get("sentAt"), now.tzinfo)
    return bool(
        str(history.get("status") or "") == "sent_receipt_only"
        and sent_at
        and streak_state.same_calendar_day(sent_at, now)
    )


def _target_unconfirmed_today(user, target_name, now):
    history = streak_state.history_entry(user, target_name, now.tzinfo)
    sent_at = _parse_sent_at(history.get("sentAt"), now.tzinfo)
    # A receipt-only attempt was accepted by the server but not corroborated by the
    # page. Treating it as "unconfirmed, therefore resendable" would send the
    # operator a duplicate of a message that was already delivered, so it is
    # excluded from the automatic resend queue here.
    if str(history.get("status") or "") == "sent_receipt_only":
        return False
    if (
        sent_at
        and streak_state.same_calendar_day(sent_at, now)
        and not _target_sent_today(user, target_name, now)
    ):
        return True
    failure = streak_state.failure_entry(user, target_name, now.tzinfo)
    last_attempt_at = _parse_sent_at(failure.get("lastAttemptAt"), now.tzinfo)
    return bool(
        last_attempt_at
        and last_attempt_at.date() == now.date()
        and str(failure.get("category") or "") == "send_unconfirmed"
    )


def _target_failed_today(user, target_name, now):
    entry = streak_state.failure_entry(user, target_name, now.tzinfo)
    last_attempt_at = _parse_sent_at(entry.get("lastAttemptAt"), now.tzinfo)
    return bool(last_attempt_at and last_attempt_at.date() == now.date())


def _account_failure_entry_today(user, now):
    cleanup_block = dict(user.get("browser_cleanup_blocked") or {})
    if cleanup_block:
        return cleanup_block  # Manual verification only; not a dated outcome.
    entry = dict(user.get("account_failure") or {})
    last_attempt_at = _parse_sent_at(entry.get("lastAttemptAt"), now.tzinfo)
    category = str(entry.get("category") or "")
    cooldown_active = bool(
        last_attempt_at
        and category in TEMPORARY_ACCOUNT_FAILURE_CATEGORIES
        and now
        < last_attempt_at
        + timedelta(minutes=_temporary_account_failure_cooldown_minutes())
    )
    if last_attempt_at and (
        last_attempt_at.date() == now.date() or cooldown_active
    ):
        return entry
    return {}


def _account_failure_attempts_today(user, now):
    return _coerce_attempt_count(_account_failure_entry_today(user, now))


def _account_failure_pause_after_attempts():
    raw_value = str(os.getenv("SPARKFLOW_ACCOUNT_FAILURE_PAUSE_AFTER_ATTEMPTS") or "2").strip()
    try:
        return max(1, int(raw_value))
    except ValueError:
        logger.warning("Invalid SPARKFLOW_ACCOUNT_FAILURE_PAUSE_AFTER_ATTEMPTS=%r, using 2", raw_value)
        return 2


def _temporary_account_failure_cooldown_minutes():
    raw_value = str(os.getenv("SPARKFLOW_TEMP_ACCOUNT_FAILURE_COOLDOWN_MINUTES") or "60").strip()
    try:
        return max(1, int(raw_value))
    except ValueError:
        logger.warning("Invalid SPARKFLOW_TEMP_ACCOUNT_FAILURE_COOLDOWN_MINUTES=%r, using 60", raw_value)
        return 60


def _account_paused_by_failure_today(user, now):
    # Unproven cleanup requires operator reconciliation, not a new day or an
    # explicit send retry. The OS lock alone does not survive process exit.
    if (user.get("browser_cleanup_blocked")
            or (user.get("account_failure") or {}).get("category") == "browser_cleanup_blocked"):
        return True
    from core import recovery_queue
    if recovery_queue.enabled() and recovery_queue.account_blocked(user, now):
        return True
    entry = _account_failure_entry_today(user, now)
    if recovery_queue.enabled():
        planned = user.get(recovery_queue.ACCOUNT_KEY) or {}
        if (entry.get('category') in {'browser_stage_timeout', 'friend_list_unavailable',
                                      'network_unavailable', 'browser_page_unavailable'}
                and isinstance(planned, dict)
                and _parse_sent_at(planned.get('sourceAt'), now.tzinfo) is not None
                and _parse_sent_at(planned.get('sourceAt'), now.tzinfo)
                == _parse_sent_at(entry.get('lastAttemptAt'), now.tzinfo)):
            # The persisted random account delay replaces the old fixed hour;
            # malformed/active planned state was already refused above.
            return False
    if (entry.get("category") not in {"browser_stage_timeout", "browser_dialog_blocked"}
            and _coerce_attempt_count(entry) < _account_failure_pause_after_attempts()):
        return False

    category = str(entry.get("category") or "")
    if category not in TEMPORARY_ACCOUNT_FAILURE_CATEGORIES:
        return True

    last_attempt_at = _parse_sent_at(entry.get("lastAttemptAt"), now.tzinfo)
    if not last_attempt_at:
        return True

    cooldown_seconds = _temporary_account_failure_cooldown_minutes() * 60
    elapsed_seconds = (now - last_attempt_at).total_seconds()
    if elapsed_seconds < cooldown_seconds:
        remaining_seconds = int(cooldown_seconds - elapsed_seconds)
        logger.info(
            "Account %s temporary account failure category=%s cooling down for %ss",
            user.get("username") or user.get("unique_id") or "unknown",
            category,
            remaining_seconds,
        )
        return True

    logger.info(
        "Account %s temporary account failure category=%s cooldown expired; allowing retry",
        user.get("username") or user.get("unique_id") or "unknown",
        category,
    )
    return False


def _friend_index_complete_today(user, now):
    meta = dict(user.get("friend_index_meta") or {})
    last_scan_at = _parse_sent_at(meta.get("lastScanAt"), now.tzinfo)
    return bool(last_scan_at and last_scan_at.date() == now.date() and meta.get("lastScanComplete"))


def _target_failure_attempts_today(user, target_name, now):
    entry = streak_state.failure_entry(user, target_name, now.tzinfo)
    last_attempt_at = _parse_sent_at(entry.get("lastAttemptAt"), now.tzinfo)
    if not last_attempt_at or last_attempt_at.date() != now.date():
        return 0
    try:
        return int(entry.get("attemptCount") or 0)
    except (TypeError, ValueError):
        return 0


def _target_failure_category_today(user, target_name, now):
    entry = streak_state.failure_entry(user, target_name, now.tzinfo)
    last_attempt_at = _parse_sent_at(entry.get("lastAttemptAt"), now.tzinfo)
    if not last_attempt_at or last_attempt_at.date() != now.date():
        return ""
    return str(entry.get("category") or "").strip()


def _target_has_non_retryable_failure_today(user, target_name, now):
    # Read the shared terminal set instead of repeating it, so a new terminal
    # category (for example a refused browser send) cannot be honoured by the
    # state machine but forgotten by the retry planners.
    state = streak_state.target_state(user, target_name, now)
    attempted_at = _parse_sent_at(state.get("lastAttemptAt"), now.tzinfo)
    state_terminal_today = bool(
        state.get("status") == streak_state.STATE_FAILED_TERMINAL
        and attempted_at and attempted_at.date() == now.date()
    )
    return state_terminal_today or (
        _target_failure_category_today(user, target_name, now)
        in streak_state.TERMINAL_FAILURE_CATEGORIES
    )


def _target_has_pre_enter_unknown_barrier_today(user, target_name, now):
    state = streak_state.target_state(user, target_name, now)
    return bool(
        streak_state.is_sent_unverified(user, target_name, now)
        and str(state.get("lastEvidenceDetail") or "")
        == "pre_enter_outcome_unknown_barrier"
    )


def manual_send_bucket(account, target, now, manual_override=False):
    """Classify a target for explicit bulk buttons, without affecting auto-retry."""
    from core import unified_schedule
    risk_manual = bool(manual_override or streak_state.manual_risk_retry_active())
    # The explicit manual risk context is limited to 8101.  8610 remains a
    # hard account-level pause even when a retry is requested.
    risk_paused = streak_state.platform_risk_active(account, now)
    refusal_8101_paused = streak_state.refusal_8101_active(account, now)
    if risk_paused or (refusal_8101_paused and not risk_manual):
        return 'blocked'
    if not account.get('enabled', True) or target not in (account.get('targets') or []):
        return None
    with streak_state.using_schedule_timezone(now.tzinfo):
        if (_target_sent_today(account, target, now) or streak_state.is_send_confirmed(account, target, now)
                or streak_state.attempt_in_progress(account, target, now)):
            return None
        if streak_state.is_sent_unverified(account, target, now) or _target_unconfirmed_today(account, target, now):
            return 'review'
        day = now.date()
        outcome = unified_schedule._outcome(account, unified_schedule.target_key(account, target), target, day, now.tzinfo)
        if outcome == 'accepted':
            return None
        if outcome == 'unknown':
            return 'review'
        health = streak_state.preflight_account(account, now)
        if risk_manual:
            from core import unified_ledger
            login_cats = set(streak_state.LOGIN_FAILURE_CATEGORIES) | {
                'identity_verification_required', 'account_identity_mismatch',
                'browser_dialog_blocked', 'browser_cleanup_blocked',
            }
            storage_fault = (unified_schedule._storage(account) or {}).get('fault')
            ledger_block = unified_ledger.account_block(
                storage_fault, day=day, now=now, generation=account.get('login_generation'),
            )
            non_risk_block = (
                bool(account.get('login_required') or account.get('needs_relogin') or account.get('browser_cleanup_blocked'))
                or (account.get('account_failure') or {}).get('category') in login_cats
                or ledger_block is not None
            )
            if non_risk_block:
                return 'blocked'
        else:
            if ((not health.get('healthy') and health.get('category') != 'network_unavailable')
                    or unified_schedule._account_block(account, day, now)):
                return 'blocked'
        state = streak_state.target_state(account, target, now)
        if (outcome == 'rejected' or _target_failed_today(account, target, now)
                or (state.get('status') in streak_state.FAILED_STATES and streak_state.state_is_from_today(state, now))):
            return 'failed'
        fault = _account_failure_entry_today(account, now)
        if any(streak_state.target_keys_match(account, target, name) for name in fault.get('affectedTargets') or []):
            return 'failed'
        return 'unsent'


def _manual_bulk_mode():
    if not personal_streak.unified_schedule_enabled() or _is_fallback_run():
        return None
    if _manual_run_failed_only():
        return 'failed'
    if _manual_run_unsent_only():
        return 'unsent'
    return None


def _pending_failed_targets(user, now):
    targets = []
    account_failure = _account_failure_entry_today(user, now)
    account_failure_targets = list(account_failure.get("affectedTargets") or [])
    if account_failure_targets:
        for target_name in user.get("targets") or []:
            if not any(
                streak_state.target_keys_match(
                    user,
                    target_name,
                    affected_target,
                )
                for affected_target in account_failure_targets
            ):
                continue
            if (
                not _target_sent_today(user, target_name, now)
                and not streak_state.attempt_in_progress(user, target_name, now)
                and not streak_state.fallback_attempted_today(user, target_name, now)
                and not _target_has_non_retryable_failure_today(
                    user, target_name, now
                )
            ):
                targets.append(target_name)
        if targets:
            return targets

    for target_name in user.get("targets") or []:
        if _target_sent_today(user, target_name, now):
            continue
        if _target_has_pre_enter_unknown_barrier_today(user, target_name, now):
            # Enter may already have dispatched. Only an explicit server
            # rejection may replace this barrier with a retryable state.
            continue
        if streak_state.attempt_in_progress(user, target_name, now):
            continue
        if streak_state.fallback_attempted_today(user, target_name, now):
            continue
        if _target_has_non_retryable_failure_today(user, target_name, now):
            # A terminal category (for example a message the server refused) is
            # today's decision for this target, so the failure queue must not
            # offer it for another attempt.
            continue
        if _target_unconfirmed_today(user, target_name, now):
            targets.append(target_name)
            continue
        if _target_failed_today(user, target_name, now):
            targets.append(target_name)
    return targets


def _pending_unsent_targets(user, now):
    retry_targets = []
    skipped_targets = []
    max_attempts = _unsent_retry_max_attempts()
    for target_name in user.get("targets") or []:
        if _target_sent_today(user, target_name, now):
            continue
        if _target_has_pre_enter_unknown_barrier_today(user, target_name, now):
            skipped_targets.append(f"{target_name}(sent_unverified)")
            continue
        if streak_state.attempt_in_progress(user, target_name, now):
            skipped_targets.append(f"{target_name}(in_flight)")
            continue
        if streak_state.fallback_attempted_today(user, target_name, now):
            skipped_targets.append(f"{target_name}(fallback_attempted)")
            continue
        if _target_has_non_retryable_failure_today(user, target_name, now):
            skipped_targets.append(f"{target_name}(non_retryable)")
            continue
        attempts_today = _target_failure_attempts_today(user, target_name, now)
        if attempts_today >= max_attempts:
            skipped_targets.append(f"{target_name}({attempts_today})")
            continue
        retry_targets.append(target_name)
    return retry_targets, skipped_targets


def _scheduled_send_time(user, target_name, send_window, now):
    if send_window.get('spreadStart'):
        minute = personal_streak.spread_target_minute(
            user, target_name, send_window['spreadStart'], send_window['endTime'], now.date())
        return now.replace(hour=minute // 60, minute=minute % 60, second=0, microsecond=0, fold=0)
    if send_window.get("exactTime"):
        hour, minute = map(int, send_window["exactTime"].split(":"))
        return now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    window_minutes = (send_window["endHour"] - send_window["startHour"]) * 60 + int(send_window.get("endMinute") or 0)
    if window_minutes <= 0:
        raise ValueError("The send window must have a positive duration")
    start_of_window = now.replace(
        hour=send_window["startHour"],
        minute=0,
        second=0,
        microsecond=0,
    )
    seed = f"{now.date().isoformat()}|{_account_identity(user)}|{target_name}"
    digest = hashlib.sha256(seed.encode("utf-8")).digest()
    offset_minutes = int.from_bytes(digest[:8], "big") % window_minutes
    return start_of_window + timedelta(minutes=offset_minutes)


def _window_boundary(now, hour):
    if int(hour) == 24:
        return now.replace(
            hour=23,
            minute=59,
            second=59,
            microsecond=0,
        )
    return now.replace(
        hour=int(hour),
        minute=0,
        second=0,
        microsecond=0,
    )


def _select_due_targets(user, send_window, now):
    from core import refusal_retry
    scope_ok, schedule_timezone = _sender_scope_timezone(user)
    if not scope_ok or streak_state.platform_risk_active(user, now):
        return [], [], [], _dedupe_group_target_aliases(list(user.get("targets") or []))
    if os.getenv("SPARKFLOW_8610_RETRY_ONLY") == "1":
        # Retired extra-pass mode must never bypass the final fallback policy.
        return [], [], [], _dedupe_group_target_aliases(list(user.get("targets") or []))
    from core import recovery_queue, automatic_recovery
    if recovery_queue.enabled() and _is_global_recovery_context():
        return automatic_recovery.project_due(user, send_window, now)
    # Scheduler decisions must use the same group namespace/alias rules as the
    # browser sender, otherwise 群聊：/群聊: aliases can each be scheduled.
    targets = _dedupe_group_target_aliases(list(user.get("targets") or []))
    if not send_window.get("enabled") or (
        _is_manual_run() and not _is_fallback_run()
    ):
        return targets, [], [], []

    phase = streak_state.schedule_phase(now, send_window)
    phase_now = (
        now - timedelta(days=1)
        if phase == "fallback"
        and now.hour < int(send_window["startHour"])
        and int(send_window["endHour"]) == 24
        else now
    )
    phase_check_times = (
        (phase_now, now)
        if phase_now != now
        else (now,)
    )
    if phase == "outside":
        already_sent = []
        pending_targets = []
        queued_failures = []
        for target_name in targets:
            if _target_sent_today(user, target_name, now):
                already_sent.append(target_name)
                continue
            if _target_failed_today(user, target_name, now):
                queued_failures.append(target_name)
                continue
            pending_targets.append((target_name, _scheduled_send_time(user, target_name, send_window, now)))
        return [], already_sent, pending_targets, queued_failures

    due_targets = []
    refusal_retry_targets = []
    already_sent = []
    pending_targets = []
    queued_failures = []
    account_paused = _account_paused_by_failure_today(user, now)
    for target_name in targets:
        if _target_sent_today(user, target_name, now):
            already_sent.append(target_name)
            continue
        scheduled_at = _scheduled_send_time(user, target_name, send_window, now)
        if refusal_retry.used_today(
                user, target_name, now, schedule_timezone=schedule_timezone):
            queued_failures.append(target_name)
            continue
        if (not account_paused and phase == "fallback"
                and _automatic_refusal_retry_eligible(
                    user, target_name, now, schedule_timezone=schedule_timezone,
                )):
            refusal_retry_targets.append(target_name)
            continue
        if any(
            streak_state.attempt_in_progress(user, target_name, check_now)
            for check_now in phase_check_times
        ):
            pending_targets.append((target_name, scheduled_at))
            continue
        if any(
            streak_state.fallback_attempted_today(
                user,
                target_name,
                check_now,
            )
            for check_now in phase_check_times
        ):
            pending_targets.append((target_name, scheduled_at))
            continue
        if any(
            streak_state.is_sent_unverified(
                user,
                target_name,
                check_now,
            )
            for check_now in phase_check_times
        ):
            pending_targets.append((target_name, scheduled_at))
            continue
        if any(
            _target_has_non_retryable_failure_today(
                user,
                target_name,
                check_now,
            )
            for check_now in phase_check_times
        ):
            queued_failures.append(target_name)
            continue
        if phase == "fallback":
            if any(
                _target_sent_today(user, target_name, check_now)
                for check_now in phase_check_times
            ):
                pending_targets.append(
                    (
                        target_name,
                        _scheduled_send_time(user, target_name, send_window, now),
                    )
                )
                continue
            if any(
                _target_has_non_retryable_failure_today(
                    user,
                    target_name,
                    check_now,
                )
                for check_now in phase_check_times
            ):
                queued_failures.append(target_name)
                continue
            if account_paused:
                pending_targets.append(
                    (
                        target_name,
                        scheduled_at,
                    )
                )
            else:
                due_targets.append(target_name)
            continue
        if _target_failed_today(user, target_name, now):
            queued_failures.append(target_name)
            continue
        if account_paused:
            pending_targets.append((target_name, scheduled_at))
        elif phase == "close-out" or now >= scheduled_at:
            due_targets.append(target_name)
        else:
            pending_targets.append((target_name, scheduled_at))
    if account_paused and (pending_targets or queued_failures):
        logger.info(
            "Account %s is paused by account-level failure attempts=%s threshold=%s",
            user.get("username") or user.get("unique_id") or "unknown",
            _account_failure_attempts_today(user, now),
            _account_failure_pause_after_attempts(),
        )
    return due_targets + refusal_retry_targets, already_sent, pending_targets, queued_failures


def _note_blocked_account_before_send(user, now):
    if _PERSONAL_BATCH_PROGRESS.get() is None:
        return
    # A failed preflight should not keep retrying an all-terminal batch.
    if any(not _target_sent_today(user, target, now)
           and not _target_failed_today(user, target, now)
           and not _target_unconfirmed_today(user, target, now)
           and not streak_state.attempt_in_progress(user, target, now)
           and not streak_state.is_sent_unverified(user, target, now)
           and not streak_state.fallback_attempted_today(user, target, now)
           for target in user.get('targets') or []):
        _note_personal_batch(blocked=True)


def _prepare_active_users_for_run(active_config, active_user_data):
    schedule_tz = _schedule_timezone(active_config)
    now = datetime.now(schedule_tz)
    if bulk := _manual_bulk_mode():
        result = []
        for account in active_user_data:
            targets = [target for target in _dedupe_group_target_aliases(account.get('targets') or [])
                       if manual_send_bucket(account, target, now) == bulk]
            if targets:
                result.append(dict(account, targets=targets))
        return result

    if not _is_manual_run() or _is_fallback_run() or os.getenv("SPARKFLOW_8610_RETRY_ONLY") == "1":
        healthy_users = []
        checked_at = now.astimezone(timezone.utc).isoformat(timespec="seconds")
        for user in active_user_data:
            preflight = streak_state.preflight_account(user, now)
            if (
                not preflight.get("healthy")
                or user.get("account_health")
                or user.get("account_failure")
            ):
                _persist_account_preflight(user, preflight, checked_at)
            if not preflight.get("healthy"):
                logger.warning(
                    "Account %s failed preflight category=%s reason=%s",
                    user.get("username") or user.get("unique_id") or "unknown",
                    preflight.get("category") or "unknown",
                    preflight.get("reason") or "",
                )
                _note_blocked_account_before_send(user, now)
                continue
            if _account_paused_by_failure_today(user, now):
                _note_blocked_account_before_send(user, now)
                continue
            healthy_users.append(user)
        active_user_data = healthy_users
        if not active_user_data:
            logger.warning("No accounts passed preflight for the scheduled run")
            return []

    if os.getenv("SPARKFLOW_8610_RETRY_ONLY") == "1":
        send_window = _normalize_send_window(active_config)
        if not send_window.get("enabled"):
            return []
        runnable_users = []
        for user in active_user_data:
            due, _, _, _ = _select_due_targets(user, send_window, now)
            if due:
                runnable_users.append(dict(user, targets=due))
        return runnable_users

    if _is_fallback_run():
        send_window = _normalize_send_window(active_config)
        if not send_window.get("enabled"):
            return []
        runnable_users = []
        for user in active_user_data:
            due_targets, _, _, _ = _select_due_targets(user, send_window, now)
            if due_targets:
                runnable_users.append(dict(user, targets=due_targets))
        return runnable_users

    if _manual_run_failed_only():
        logger.info("SPARKFLOW_MANUAL_RUN=1, retrying queued failures only")
        runnable_users = []
        for user in active_user_data:
            retry_targets = _pending_failed_targets(user, now)
            already_sent = [target for target in user.get("targets") or [] if _target_sent_today(user, target, now)]
            logger.info(
                "manual-retry user=%s retryTargetCount=%s strongConfirmedToday=%s",
                user.get("username", "unknown"),
                len(retry_targets),
                len(already_sent),
            )
            if retry_targets:
                runnable_user = dict(user)
                runnable_user["targets"] = retry_targets
                runnable_users.append(runnable_user)
        if not runnable_users:
            logger.info("No queued failures are pending for manual retry")
        return runnable_users

    if _manual_run_unsent_only():
        logger.info(
            "SPARKFLOW_MANUAL_RUN=1 and SPARKFLOW_MANUAL_UNSENT_ONLY=1, retrying today's unsent targets only"
        )
        runnable_users = []
        for user in active_user_data:
            retry_targets, skipped_targets = _pending_unsent_targets(user, now)
            already_sent = [target for target in user.get("targets") or [] if _target_sent_today(user, target, now)]
            logger.info(
                "manual-unsent user=%s retryTargetCount=%s strongConfirmedToday=%s skippedCount=%s",
                user.get("username", "unknown"),
                len(retry_targets),
                len(already_sent),
                len(skipped_targets),
            )
            if retry_targets:
                runnable_user = dict(user)
                runnable_user["targets"] = retry_targets
                runnable_users.append(runnable_user)
        if not runnable_users:
            logger.info("No unsent targets are pending for manual retry")
        return runnable_users

    if _is_manual_run():
        logger.info("SPARKFLOW_MANUAL_RUN=1, bypassing daily send window")
        return [dict(user, targets=list(user.get("targets") or [])) for user in active_user_data]

    send_window = _normalize_send_window(active_config)
    if not send_window.get("enabled"):
        if send_window.get("invalid"):
            logger.error("Not sending because dailySendWindow is invalid")
            return []
        return [dict(user, targets=list(user.get("targets") or [])) for user in active_user_data]

    logger.info(
        "dailySendWindow enabled startHour=%s endHour=%s intervalMinutes=%s phase=%s timezone=%s now=%s",
        send_window["startHour"],
        send_window["endHour"],
        send_window["scheduleIntervalMinutes"],
        streak_state.schedule_phase(now, send_window),
        getattr(schedule_tz, "key", str(schedule_tz)),
        now.isoformat(timespec="seconds"),
    )

    runnable_users = []
    for user in active_user_data:
        due_targets, already_sent, pending_targets, queued_failures = _select_due_targets(user, send_window, now)
        logger.info(
            "windowed user=%s due=%s strongConfirmed=%s pending=%s queuedFailures=%s",
            user.get("username", "unknown"),
            len(due_targets),
            len(already_sent),
            len(pending_targets),
            len(queued_failures),
        )
        if due_targets:
            runnable_user = dict(user)
            runnable_user["targets"] = due_targets
            runnable_users.append(runnable_user)

    if not runnable_users:
        logger.info("No targets are due for the current windowed run")
    return runnable_users


def _account_match_tokens(user):
    tokens = set()
    username = str(user.get("username") or "").strip()
    unique_id = str(user.get("unique_id") or "").strip()
    normalized_unique_id = normalize_unique_id(unique_id)
    if username:
        tokens.add(username.lower())
    if unique_id:
        tokens.add(unique_id.lower())
    if normalized_unique_id:
        tokens.add(normalized_unique_id.lower())
    return tokens


def _find_matching_account(accounts, user):
    return streak_state.find_matching_account(accounts, user)


def _persist_group_target_rename_notice(user, configured, current_name):
    """Persist a bound group's current display name without affecting delivery."""
    configured_name = parse_chat_target(configured)[1]
    renamed = _normalize_target_name(current_name) != _normalize_target_name(configured_name)

    def mutate(accounts):
        matched = _find_matching_account(accounts, user)
        if matched is None:
            return None, False
        notices = dict(matched.get("group_target_notices") or {})
        if renamed:
            notices[configured] = {
                "kind": "renamed",
                "currentName": current_name,
                "at": datetime.now(timezone.utc).isoformat(),
            }
        else:
            notices.pop(configured, None)
        if notices:
            matched["group_target_notices"] = notices
        else:
            matched.pop("group_target_notices", None)
        return dict(matched), True

    try:
        persisted = update_user_data(mutate, force_reload=True)
    except Exception as exc:
        logger.warning("Could not persist group rename notice for user=%s target=%s: %s", user.get("username", "unknown"), configured, exc)
        return
    if persisted is None:
        logger.warning("Could not find account to persist group rename notice for user=%s target=%s", user.get("username", "unknown"), configured)
        return
    if renamed:
        user.setdefault("group_target_notices", {})[configured] = dict(persisted["group_target_notices"][configured])
    else:
        notices = dict(user.get("group_target_notices") or {})
        notices.pop(configured, None)
        if notices:
            user["group_target_notices"] = notices
        else:
            user.pop("group_target_notices", None)


def _coerce_attempt_count(entry):
    try:
        return int(dict(entry or {}).get("attemptCount") or 0)
    except (TypeError, ValueError):
        return 0


def _record_verified_browser(user):
    def mutate(accounts):
        matched = _find_matching_account(accounts, user)
        if matched is None or not session_check.current_sender(matched, user):
            return False, False
        session_check.record_check(matched, "send")
        return True, True

    return update_user_data(mutate, force_reload=True)


def _persist_account_send_failure(user, category, reason, attempted_at, affected_targets=None):
    affected_targets = list(affected_targets or [])
    _note_personal_batch(blocked=True)
    send_run_telemetry.emit(
        logger, 'account_failure', mode=send_run_telemetry.account_mode(user, run_mode=_current_run_mode()),
        category=category, stage=send_run_telemetry.browser_failure_stage(reason),
        target_count=len(affected_targets),
    )

    def mutate(accounts):
        matched = _find_matching_account(accounts, user)
        if matched is None:
            return None, False
        existing_entry = dict(matched.get("account_failure") or {})
        entry = {
            "category": category,
            "reason": reason,
            "firstAttemptAt": existing_entry.get("firstAttemptAt") or attempted_at,
            "lastAttemptAt": attempted_at,
            "attemptCount": _coerce_attempt_count(existing_entry) + 1,
            "lastRunMode": _current_run_mode(),
            "affectedTargets": affected_targets,
        }
        # An account navigation/login failure is not a new target outcome.
        # Preserve target receipts, including the current rejection needed by
        # the bounded retry policy; deleting nickname keys can expose stale
        # stable-id entries and make the planner disagree with dispatch.
        matched["account_failure"] = entry
        session_check.record_check(matched, "send", category, attempted_at)
        from core import automatic_recovery, unified_schedule
        at = parse_sent_at(attempted_at, timezone.utc) or datetime.now(timezone.utc)
        if user.get(unified_schedule.TICKET):
            if str(matched.get('login_generation') or '') != str(user.get('login_generation') or ''):
                return None, False
            # Only account-wide guard failures enter the transient cooldown.
            # A row-level mismatch goes through _persist_browser_send_failure.
            account_fault = ('browser_page_unavailable' if category in {
                'friend_identity_unavailable', 'friend_identity_mismatch', 'group_identity_unavailable',
            } else category)
            unified_schedule.record_account_fault(matched, user, at, account_fault)
        else:
            automatic_recovery.record_account_fault(matched, at, category, attempted_at)
        if category == "browser_cleanup_blocked":
            # Independent sticky safety state: late results must never clear it.
            matched.setdefault("browser_cleanup_blocked", dict(entry))
        return (dict(matched), dict(entry)), True

    saved = update_user_data(mutate, force_reload=True)
    if saved is None:
        logger.warning(
            "Could not find account to persist account-level browser failure for user=%s",
            user.get("username", "unknown"),
        )
        return

    matched_account, entry = saved

    user["account_failure"] = dict(entry)
    if category == "browser_cleanup_blocked":
        user.setdefault("browser_cleanup_blocked", dict(entry))
    logger.warning(
        "Paused browser sends for account %s category=%s affectedTargets=%s reason=%s",
        matched_account.get("username", "unknown"),
        category,
        affected_targets,
        reason,
    )


def _clear_account_send_failure(user):
    def mutate(accounts):
        matched = _find_matching_account(accounts, user)
        if matched is None:
            return None, False
        changed = matched.pop("account_failure", None) is not None
        return matched, changed

    update_user_data(mutate, force_reload=True)
    user.pop("account_failure", None)


def _persist_friend_index(user, friend_records, scanned_at, *, scan_complete, missing_targets=None):
    def mutate(accounts):
        snapshot = user.get("_refresh_snapshot")
        if snapshot:
            matched = next((row for row in accounts if row.get("account_ref") == snapshot.get("account_ref")), None)
        else:
            matched = _find_matching_account(accounts, user)
        if snapshot and not same_login_snapshot(matched, snapshot):
            return None, False
        if matched is None:
            return None, False
        existing_index = dict(matched.get("friend_index") or {})
        for normalized_name, record in (friend_records or {}).items():
            entry = dict(existing_index.get(normalized_name) or {})
            new_keys = list(record.get("stableKeys") or [])
            if new_keys and not any(
                str(key).startswith(("peer:", "sec:")) for key in new_keys
            ):
                # DOM keys never carry the friend uid; keep the uid keys learned
                # from the page's user_detail responses.
                new_keys = [
                    key
                    for key in entry.get("stableKeys") or []
                    if str(key).startswith(("peer:", "sec:"))
                ] + new_keys
            entry.update(
                {
                    "visibleName": record.get("visibleName") or "",
                    "normalizedName": normalized_name,
                    "stableKeys": list(
                        new_keys or entry.get("stableKeys") or []
                    ),
                    "lastSeenAt": scanned_at,
                }
            )
            existing_index[normalized_name] = entry

        meta = {
            "lastScanAt": scanned_at,
            "lastScanComplete": bool(scan_complete),
            "scannedCount": len(friend_records or {}),
            "missingTargets": list(missing_targets or []),
        }
        matched["friend_index"] = existing_index
        matched["friend_index_meta"] = meta
        if (scan_complete and friend_records
                and (matched.get("account_failure") or {}).get("category") in TEMPORARY_ACCOUNT_FAILURE_CATEGORIES):
            matched.pop("account_failure", None)
        return (dict(existing_index), dict(meta), dict(matched)), True

    saved = update_user_data(mutate, force_reload=True)
    if saved is None:
        logger.warning(
            "Could not find account to persist friend index for user=%s",
            user.get("username", "unknown"),
        )
        return False

    existing_index, meta, matched_account = saved

    user["friend_index"] = dict(existing_index)
    user["friend_index_meta"] = dict(meta)
    if scan_complete and friend_records:
        saved_failure = matched_account.get("account_failure") or {}
        if saved_failure:
            user["account_failure"] = dict(saved_failure)
        else:
            user.pop("account_failure", None)

    logger.info(
        "Persisted friend index for %s scanned=%s complete=%s missingTargets=%s",
        matched_account.get("username", "unknown"),
        len(friend_records or {}),
        bool(scan_complete),
        list(missing_targets or []),
    )
    return True


def record_friend_scan(user, names, *, scan_complete, targets=None, missing_targets=None, scanned_at=None):
    """Persist friend-index data from a name-level console refresh scan.

    The console refresh only collects display names, so it must never erase the
    stable keys gathered by the send-time scan (``_persist_friend_index`` keeps
    the previous keys when the new record has none). ``scan_complete`` must be
    passed truthfully: an incomplete scan is recorded as incomplete so the send
    flow still rescans instead of trusting a partial list.
    """

    records = {}
    for name in names or []:
        display_name = str(name or "").strip()
        if not display_name:
            continue
        normalized_name = _normalize_target_name(display_name)
        record = records.setdefault(
            normalized_name,
            {
                "visibleName": display_name,
                "normalizedName": normalized_name,
                "stableKeys": [],
            },
        )
        if not record["visibleName"]:
            record["visibleName"] = display_name
    if missing_targets is None:
        found = set(records)
        missing_targets = [
            str(target).strip()
            for target in (targets or [])
            if str(target or "").strip()
            and _normalize_target_name(str(target).strip()) not in found
        ]
    persisted = _persist_friend_index(
        user,
        records,
        scanned_at or datetime.now(timezone.utc).isoformat(timespec="seconds"),
        scan_complete=bool(scan_complete),
        missing_targets=list(missing_targets),
    )
    return records if persisted is not False else False


def _log_rejected_state_transition(action, user, target_name, state, now, *, requested, detail=""):
    """Log a write the state machine refused, with the state that was kept."""
    event_at = streak_state.state_event_at(state)
    logger.warning(
        "State machine rejected %s for user=%s target=%s requested=%s "
        "existingStatus=%s existingEventAt=%s rejection=%s detail=%s",
        action,
        user.get("username", "unknown"),
        target_name,
        requested,
        str(dict(state or {}).get("status") or ""),
        event_at.isoformat(timespec="seconds") if event_at else "",
        streak_state.failure_rejection_reason(state, now)
        if action == "browser send failure"
        else "existing_state_preferred",
        detail,
    )


def _persist_browser_send_failure(user, target_name, message, category, reason, attempted_at, server_receipt=None, override_sent_unverified=False):
    state_now = parse_sent_at(attempted_at, timezone.utc) or datetime.now(timezone.utc)
    rejected = {}
    platform_risk = category == "send_rejected" and streak_state.platform_refusal(server_receipt)
    platform_8101 = category == "send_rejected" and streak_state.platform_8101_refusal(server_receipt)

    def mutate(accounts):
        matched = _find_matching_account(accounts, user)
        if matched is None:
            return None, False
        if platform_risk:
            streak_state.pause_for_platform_risk(matched, user, state_now)
        if platform_8101:
            streak_state.pause_for_refusal_8101(matched, user, state_now)
        state = streak_state.mark_failed(
            matched,
            target_name,
            category=category,
            reason=reason,
            retryable=category not in streak_state.TERMINAL_FAILURE_CATEGORIES,
            now=state_now,
            strategy="browser",
            override_sent_unverified=override_sent_unverified,
        )
        if (
            state.get("status") not in streak_state.FAILED_STATES
            or str(state.get("lastErrorCategory") or "") != str(category or "")
            or str(state.get("lastAttemptAt") or "")
            != state_now.isoformat(timespec="seconds")
        ):
            rejected["state"] = dict(state)
            return None, platform_risk
        queue = dict(matched.get("failure_queue") or {})
        existing_entry = streak_state.failure_entry(
            matched,
            target_name,
            state_now.tzinfo,
        )
        queue[target_name] = {
            "category": category,
            "reason": reason,
            # Refusal diagnostics do not need a copy of the attempted content.
            "message": "" if category == "send_rejected" else message,
            "firstAttemptAt": existing_entry.get("firstAttemptAt") or attempted_at,
            "lastAttemptAt": attempted_at,
            "attemptCount": _coerce_attempt_count(existing_entry) + 1,
            "lastRunMode": _current_run_mode(),
        }
        if server_receipt:
            queue[target_name]["serverReceipt"] = server_receipt
        matched["failure_queue"] = queue
        # Recovery reads may canonicalize the nickname key to a stable target
        # identity in this same mapping. Capture the new receipt before that
        # rekey, otherwise the transaction raises and loses the failure result.
        saved_failure = dict(queue[target_name])
        from core import automatic_recovery, unified_schedule
        if user.get(unified_schedule.TICKET):
            if category == 'send_rejected' and override_sent_unverified and _receipt_rejection(server_receipt or {}):
                unified_schedule.record_outcome(matched, user, target_name, 'rejected')
                if not platform_risk:
                    unified_schedule.record_account_healthy(matched, user)
            else:
                unified_schedule.record_pre_dispatch_failure(matched, user, target_name, category)
        elif not platform_risk:
            automatic_recovery.record_refusal(matched, target_name, state_now)
        return (saved_failure, dict(matched)), True

    saved = update_user_data(mutate, force_reload=True)
    if saved is None:
        if "state" in rejected:
            _log_rejected_state_transition(
                "browser send failure",
                user,
                target_name,
                rejected["state"],
                state_now,
                requested=category,
                detail=reason,
            )
            return
        logger.warning(
            "Could not find account to persist browser send failure for user=%s target=%s",
            user.get("username", "unknown"),
            target_name,
        )
        return

    queue_entry, matched_account = saved
    if platform_risk:
        user["platform_risk_until"] = matched_account["platform_risk_until"]
    if platform_8101:
        user["refusal_8101_until"] = matched_account["refusal_8101_until"]

    state = streak_state.mark_failed(
        user,
        target_name,
        category=category,
        reason=reason,
        retryable=category not in streak_state.TERMINAL_FAILURE_CATEGORIES,
        now=state_now,
        strategy="browser",
        override_sent_unverified=override_sent_unverified,
    )
    if (
        state.get("status") not in streak_state.FAILED_STATES
        or str(state.get("lastErrorCategory") or "") != str(category or "")
        or str(state.get("lastAttemptAt") or "")
        != state_now.isoformat(timespec="seconds")
    ):
        return
    user_queue = dict(user.get("failure_queue") or {})
    user_queue[target_name] = dict(queue_entry)
    user["failure_queue"] = user_queue

    logger.warning(
        "Queued failed browser send for %s/%s category=%s reason=%s",
        matched_account.get("username", "unknown"),
        target_name,
        category,
        reason,
    )


def _persist_browser_pre_enter_unknown(user, target_name, message, attempted_at):
    """Durably block a group resend before dispatching Enter.

    This records a *potential* unknown send, not a claimed delivery.  If the
    process dies after this write but before Enter is dispatched, the group may
    require manual verification even though it was not sent.  That conservative
    false positive is intentional: losing this durable barrier could resend a
    message whose Enter dispatch actually reached the browser or server.
    """
    del message
    state_now = parse_sent_at(attempted_at, timezone.utc) or datetime.now(timezone.utc)
    expected_sent_at = state_now.isoformat(timespec="seconds")
    expected_run_id = str(_ACTIVE_RUN_ID or "")

    def mutate(accounts):
        matched = _find_matching_account(accounts, user)
        if matched is None:
            return None, False
        from core import unified_schedule
        if not unified_schedule.record_barrier(matched, user, target_name, state_now):
            return None, False
        state = streak_state.mark_sent_unverified(
            matched,
            target_name,
            strategy="browser",
            run_id=expected_run_id,
            now=state_now,
            detail="pre_enter_outcome_unknown_barrier",
        )
        return dict(state), True

    try:
        if update_user_data(mutate, force_reload=True) is None:
            return False
        # update_user_data returns a deepcopy of the mutator result, not an
        # independent durable readback. It may therefore describe a write that
        # was later overwritten before Enter can be dispatched.
        persisted_accounts = get_userData(force_reload=True)
        persisted_user = _find_matching_account(persisted_accounts, user)
        persisted_ref = (
            streak_state.resolve_target_ref(persisted_user, target_name)
            if persisted_user is not None
            else ""
        )
        persisted_states = (
            persisted_user.get("target_states") if persisted_user is not None else None
        )
        persisted_state = (
            dict(persisted_states.get(persisted_ref) or {})
            if isinstance(persisted_states, dict) and persisted_ref
            else {}
        )
    except Exception:
        logger.exception(
            "Could not persist/read pre-Enter unknown barrier for user=%s target=%s",
            user.get("username", "unknown"),
            target_name,
        )
        return False
    if (
        persisted_state.get("status") != streak_state.STATE_SENT_UNVERIFIED
        or str(persisted_state.get("lastEvidenceDetail") or "")
        != "pre_enter_outcome_unknown_barrier"
        or str(persisted_state.get("sentAt") or "") != expected_sent_at
        or str(persisted_state.get("targetRef") or "") != persisted_ref
        or (
            expected_run_id
            and str(persisted_state.get("runId") or "") != expected_run_id
        )
    ):
        logger.warning(
            "Pre-Enter unknown barrier readback did not match for user=%s target=%s",
            user.get("username", "unknown"),
            target_name,
        )
        return False
    # Mirror the exact run id and timestamp used by the native readback CAS.
    user.setdefault("target_states", {})[persisted_ref] = deepcopy(persisted_state)
    return True


async def _observe_native_bubble(page, chat_input, user, target, bound_id, label,
                                 before, dispatch_ms, before_indicator, receipt):
    """Read after a single click. Never authorize another dispatch here."""
    from core import receipt_recheck
    if before is None:
        return None
    need_ids = receipt.get('clientMessageFingerprint') or receipt.get('serverMessageFingerprint')
    for attempt in range(9):
        if attempt:
            await asyncio.sleep(0.3)
        after = await receipt_recheck.native_snapshot(page)
        indicator = await _detect_send_failure_indicator(page)
        if indicator and indicator != before_indicator:
            return None
        found = receipt_recheck.new_native_emoji(before, after, label, dispatch_ms, receipt=receipt)
        if not found or (need_ids and not receipt_recheck.native_receipt_matches(found, receipt)):
            continue
        if parse_chat_target(target)[0] == 'group':
            ok, _ = await _verify_open_group_conversation(page, chat_input, bound_id)
        else:
            ok, _ = await friend_chat_guard.verify_friend(page, user, target, arm=False, wait=False)
        return found if ok else None
    return None


def _record_native_pending(user, target, message, dispatch_ms, observation):
    """Keep the pre-click barrier until the same own sticker is seen in a fresh session."""
    from core import receipt_recheck
    ref = streak_state.resolve_target_ref(user, target)
    before = (user.get("target_states") or {}).get(ref) or {}
    now = datetime.now(timezone.utc)

    def mutate(accounts):
        account = _find_matching_account(accounts, user)
        if (account is None or not same_login_snapshot(account, user)
                or streak_state.resolve_target_ref(account, target) != ref
                or streak_state.target_uid_binding(account, target) != streak_state.target_uid_binding(user, target)):
            return None, False
        state = (account.get("target_states") or {}).get(ref) or {}
        if (state.get("status") != streak_state.STATE_SENT_UNVERIFIED
                or state.get("lastEvidenceDetail") != "pre_enter_outcome_unknown_barrier"
                or not state.get("sentAt") or state["sentAt"] != before.get("sentAt")
                or state.get("runId") != before.get("runId")):
            return None, False
        state.update(confirmationSource="native_emoji_pending", lastEvidenceDetail="native_emoji_pending")
        entry = {"status": streak_state.STATE_SENT_UNVERIFIED, "message": message,
                 "sentAt": state["sentAt"], "confirmationSource": "native_emoji_pending",
                 "confirmationLevel": "weak", "needsVerification": True,
                 "confirmationDetail": "已点击互动表情，尚未核实历史记录，不自动重发"}
        account.setdefault("message_history", {})[target] = entry
        if observation:
            receipt_recheck.enqueue_on_receipt_only(
                account, target, sent_at=state["sentAt"], dispatched_at_ms=dispatch_ms,
                native_observation=observation, now=now,
            )
        return deepcopy(account), True

    updated = update_user_data(mutate, force_reload=True)
    if updated:
        for key in ("message_history", "target_states", receipt_recheck.QUEUE_KEY):
            if key in updated:
                user[key] = updated[key]


def _persist_browser_send_success(
    user,
    target_name,
    message,
    sent_at,
    server_receipt=None,
    detail="",
    dom_bubble_seen=None,
    *,
    original_sent_at=None,
    baseline_client_id=None,
    baseline_created_ms=None,
    dispatch_ms=None,
    receipt_emoji=None,
    native_observation=None,
):
    state_now = parse_sent_at(sent_at, timezone.utc) or datetime.now(timezone.utc)
    source_sent_at = original_sent_at or sent_at
    baseline_client_fingerprint = None
    if isinstance(baseline_client_id, str) and 1 <= len(baseline_client_id.encode("utf-8")) <= 128:
        baseline_client_fingerprint = hashlib.sha256(
            baseline_client_id.encode("utf-8")
        ).hexdigest()
    strong_receipt = streak_state.receipt_is_strong(server_receipt)
    # A strong receipt means the server accepted the message, but a receipt alone
    # must not be reported as a strong confirmation when the page itself showed no
    # new own-message bubble. Such an attempt is neither confirmed nor a candidate
    # for the automatic resend queue: resending would duplicate a message the
    # server already accepted.
    receipt_only = bool(strong_receipt and dom_bubble_seen is False)
    receipt_summary = ""
    if isinstance(server_receipt, dict):
        receipt_summary = "message_send http={} logid={}".format(
            server_receipt.get("httpStatus"),
            server_receipt.get("logid") or "",
        )
    strong_entry = {
        "message": message,
        "sentAt": sent_at,
        "status": (
            "sent_receipt_only"
            if receipt_only
            else ("confirmed" if strong_receipt else streak_state.STATE_SENT_UNVERIFIED)
        ),
        "confirmationLevel": (
            "receipt_only"
            if receipt_only
            else ("strong" if strong_receipt else "weak")
        ),
        "confirmationSource": (
            "cdp_message_send_receipt_without_dom_bubble"
            if receipt_only
            else (
                "cdp_message_send_receipt"
                if strong_receipt
                else "browser_visible_count_increased"
            )
        ),
        "confirmationDetail": (
            receipt_summary
            if strong_receipt and not receipt_only
            else str(
                detail
                or receipt_summary
                or "browser_visible_count_increased"
            )
        ),
        "needsVerification": not strong_receipt or receipt_only,
    }
    if server_receipt:
        strong_entry["serverReceipt"] = server_receipt
    rejected = {}

    def mutate(accounts):
        matched = _find_matching_account(accounts, user)
        if matched is None:
            return None, False
        expected_iso = state_now.isoformat(timespec="seconds")
        if strong_receipt:
            state = streak_state.mark_send_confirmed(
                matched,
                target_name,
                strategy="browser",
                now=state_now,
                source="cdp_message_send_receipt",
                detail=receipt_summary,
            )
            state_accepted = bool(
                state.get("status") == streak_state.STATE_SEND_CONFIRMED
                and str(state.get("confirmedAt") or "") == expected_iso
            )
        else:
            state = streak_state.mark_sent_unverified(
                matched,
                target_name,
                strategy="browser",
                now=state_now,
                detail=strong_entry["confirmationDetail"],
            )
            state_accepted = bool(
                state.get("status") == streak_state.STATE_SENT_UNVERIFIED
                and str(state.get("sentAt") or "") == expected_iso
            )
        if not state_accepted:
            rejected["state"] = dict(state)
            return None, False
        history = dict(matched.get("message_history") or {})
        history[target_name] = dict(strong_entry)
        matched["message_history"] = history
        if receipt_only:
            target_ref = streak_state.resolve_target_ref(matched, target_name)
            states = matched.get("target_states")
            target_state = states.get(target_ref) if isinstance(states, dict) else None
            if isinstance(target_state, dict):
                target_state.update(
                    confirmationLevel="receipt_only",
                    confirmationSource="cdp_message_send_receipt_without_dom_bubble",
                    needsVerification=True,
                )
            # Queue the read-only corroboration in this exact storage mutation so
            # its attempt id and due-at marker are CAS-bound to the receipt-only
            # history row.  The queue receives metadata only, never ``message``.
            from core import receipt_recheck
            job = receipt_recheck.enqueue_on_receipt_only(
                matched,
                target_name,
                sent_at=source_sent_at,
                dispatched_at_ms=dispatch_ms,
                baseline_client_fingerprint=baseline_client_fingerprint,
                baseline_created_ms=baseline_created_ms,
                **({'receipt_emoji': receipt_emoji, 'native_observation': native_observation}
                   if receipt_emoji else {}),
                receipt_client_fingerprint=(server_receipt or {}).get("clientMessageFingerprint"),
                receipt_server_fingerprint=(server_receipt or {}).get("serverMessageFingerprint"),
                now=state_now,
            )
            if isinstance(job, dict):
                attempt_id = str(job.get("attemptId") or "")
                due_at = str(job.get("dueAt") or "")
                # Resolving a binding can move the nickname key to a stable ref.
                history = matched['message_history']
                history_key = target_name if target_name in history else target_ref
                queued_history = dict(history[history_key])
                if attempt_id:
                    queued_history["receiptRecheckAttemptId"] = attempt_id
                if due_at:
                    queued_history["delayedVerificationDueAt"] = due_at
                history[history_key] = queued_history
                matched["message_history"] = history
                if isinstance(target_state, dict):
                    if attempt_id:
                        target_state["receiptRecheckAttemptId"] = attempt_id
                    if due_at:
                        target_state["delayedVerificationDueAt"] = due_at
        streak_state.clear_failure_entries(matched, target_name)
        matched.pop("account_failure", None)
        from core import recovery_queue, unified_schedule
        if user.get(unified_schedule.TICKET):
            unified_schedule.record_outcome(matched, user, target_name, 'accepted' if strong_receipt else 'unknown')
            unified_schedule.record_account_healthy(matched, user)
        elif strong_receipt and recovery_queue.enabled():
            recovery_queue.finish_target(matched, target_name, state_now)
        return dict(matched), True

    matched_account = update_user_data(mutate, force_reload=True)
    if matched_account is None:
        if "state" in rejected:
            _log_rejected_state_transition(
                "browser send success",
                user,
                target_name,
                rejected["state"],
                state_now,
                requested=(
                    streak_state.STATE_SEND_CONFIRMED
                    if strong_receipt
                    else streak_state.STATE_SENT_UNVERIFIED
                ),
            )
            return
        logger.warning(
            "Could not find account to persist browser send history for user=%s target=%s",
            user.get("username", "unknown"),
            target_name,
        )
        return

    expected_iso = state_now.isoformat(timespec="seconds")
    if strong_receipt:
        # Receipt-only enqueue already wrote CAS metadata into the durable state.
        # Mirror that exact record instead of recreating a same-rank candidate
        # that may discard receiptRecheckAttemptId/delayedVerificationDueAt.
        persisted_ref = streak_state.resolve_target_ref(matched_account, target_name)
        persisted_states = matched_account.get("target_states")
        persisted_state = (
            deepcopy(persisted_states.get(persisted_ref))
            if isinstance(persisted_states, dict)
            else None
        )
        if receipt_only and isinstance(persisted_state, dict):
            target_ref = streak_state.resolve_target_ref(user, target_name)
            user.setdefault("target_states", {})[target_ref] = persisted_state
            state = deepcopy(persisted_state)
        else:
            state = streak_state.mark_send_confirmed(
                user,
                target_name,
                strategy="browser",
                now=state_now,
                source="cdp_message_send_receipt",
                detail=receipt_summary,
            )
        state_accepted = bool(
            state.get("status") == streak_state.STATE_SEND_CONFIRMED
            and str(state.get("confirmedAt") or "") == expected_iso
        )
    else:
        state = streak_state.mark_sent_unverified(
            user,
            target_name,
            strategy="browser",
            now=state_now,
            detail="browser_visible_count_increased",
        )
        state_accepted = bool(
            state.get("status") == streak_state.STATE_SENT_UNVERIFIED
            and str(state.get("sentAt") or "") == expected_iso
        )
    if not state_accepted:
        return
    # Mirror the durable account returned by update_user_data rather than
    # enqueueing a second attempt against the caller's stale object.
    if receipt_only:
        for key in ("receipt_recheck_queue", "receiptRecheckQueue", "receipt_rechecks"):
            if key in matched_account:
                user[key] = deepcopy(matched_account[key])
            else:
                user.pop(key, None)
    user_history = dict(user.get("message_history") or {})
    persisted_history = dict(matched_account.get("message_history") or {})
    if receipt_only and persisted_ref in persisted_history and target_name not in persisted_history:
        user_history.pop(target_name, None)
        user_history[persisted_ref] = dict(persisted_history[persisted_ref])
    else:
        user_history[target_name] = dict(persisted_history.get(target_name) or strong_entry)
    user["message_history"] = user_history
    streak_state.clear_failure_entries(user, target_name)
    user.pop("account_failure", None)

    logger.info(
        "Persisted browser send history for %s/%s at %s",
        matched_account.get("username", "unknown"),
        target_name,
        sent_at,
    )


def _persist_browser_recovery_outcome(
    user,
    target_name,
    message,
    sent_at,
    *,
    detail="",
    server_receipt=None,
):
    _persist_browser_send_success(
        user,
        target_name,
        message,
        sent_at,
        server_receipt=server_receipt,
        detail=detail,
    )


def _split_sender_modes(active_config, runnable_user_data):
    if not active_config.get('useProtocolSender', True):
        return [], runnable_user_data
    if interactive_emoji.configured(active_config):
        return (runnable_user_data, []) if active_config.get('protocolDryRun') else ([], runnable_user_data)

    from core import refusal_retry

    browser_sender_accounts = {
        str(item).strip().lower()
        for item in (active_config.get("browserSenderAccounts") or [])
        if str(item).strip()
    }
    now = datetime.now(_schedule_timezone())
    protocol_users = []
    browser_users = []
    for user in runnable_user_data:
        targets = _dedupe_group_target_aliases(list(user.get("targets") or []))
        browser_targets = []
        protocol_targets = []
        account_requires_browser = bool(
            _account_match_tokens(user) & browser_sender_accounts
        )
        for target in targets:
            target_kind = parse_chat_target(target)[0]
            # Group chats have no peer identity contract for the protocol sender.
            # Strict 8101 retries use the browser claim wrapper, which owns the
            # shared durable reservation and its independent readback.
            if (
                target_kind == "group"
                or account_requires_browser
                or (refusal_retry.explicit_retryable_rejection(user, target, now)
                    and not refusal_retry.rejection_precedes_today(user, target, now))
            ):
                browser_targets.append(target)
            elif target_kind == "friend":
                protocol_targets.append(target)
        # Keep every browser-routed target for an account in one row.  This lets
        # the browser wrapper order ordinary group work before retry work.
        if browser_targets:
            browser_users.append(dict(user, targets=browser_targets))
        if protocol_targets:
            protocol_users.append(dict(user, targets=protocol_targets))
    return protocol_users, browser_users


def _browser_login_generation_current(user):
    """Fail closed on a saved re-login, deletion or ambiguous stable record."""
    try:
        accounts = get_userData(force_reload=True)
        ref = str(user.get("account_ref") or "")
        if ref:
            matches = [a for a in accounts if str(a.get("account_ref") or "") == ref]
            matched = matches[0] if len(matches) == 1 else None
        else:
            matched = _find_matching_account(accounts, user)
        risk_paused = matched is not None and (streak_state.platform_risk_active(matched) or streak_state.refusal_8101_active(matched))
        return (matched is not None and not (risk_paused and not streak_state.manual_risk_retry_active())
                and session_check.current_sender(matched, user)
                and normalize_unique_id(matched.get("unique_id")) == normalize_unique_id(user.get("unique_id"))
                and str(matched.get("login_generation") or "") == str(user.get("login_generation") or ""))
    except Exception:
        return False


async def _browser_dispatch_is_current(user, target_name):
    from core import automatic_recovery, unified_schedule
    if get_config(force_reload=True).get("protocolDryRun"):
        return False
    if user.get(unified_schedule.TICKET):
        return unified_schedule.permitted(user, target_name, dispatch=True)
    return (automatic_recovery.dispatch_allowed(user, target=target_name)
            and not send_pause.should_pause_sending() and personal_streak.authorized(user)
            and personal_streak.within_send_window(user)
            and _browser_login_generation_current(user))


async def _dispatch_browser_emoji_if_current(user, page, chat_input, target_name, bound_id, label):
    if not await _browser_dispatch_is_current(user, target_name):
        return False
    if parse_chat_target(target_name)[0] == 'group':
        return bool(bound_id) and await saas_group_guard.click_interactive_emoji(page, chat_input, bound_id, label)
    return await friend_chat_guard.click_interactive_emoji(page, user, target_name, label)


async def _dispatch_browser_enter_if_current(user, chat_input, target_name=None):
    # Read inside the dispatch task, not before it is queued by the stage wrapper.
    if not await _browser_dispatch_is_current(user, target_name):
        return False
    await chat_input.press("Enter")
    return True


def _mark_browser_target_in_flight(
    user,
    target_name,
    *,
    run_id="",
    fallback=False,
    allow_retry=False,
):
    effective_run_id = str(run_id or _ACTIVE_RUN_ID or "")
    if not effective_run_id:
        return False
    from core import automatic_recovery, recovery_queue, unified_schedule
    unified = user.get(unified_schedule.TICKET)
    if unified and not unified_schedule.permitted(user, target_name):
        return False
    if user.get(automatic_recovery.TICKET):
        return automatic_recovery.claim(user, target_name, effective_run_id)
    if recovery_queue.enabled() and os.getenv('SPARKFLOW_RECOVERY_PASS') == '1':
        return False  # A recovery tick requires its single-target ticket.
    from core import refusal_retry
    now = unified_schedule.clock() if unified else datetime.now(_schedule_timezone())
    scope_ok, schedule_timezone = (True, _schedule_timezone()) if unified else _sender_scope_timezone(user)
    if not scope_ok:
        return False
    bulk = None if unified else _manual_bulk_mode()

    def permission(account):
        platform_risk_paused = streak_state.platform_risk_active(account, now)
        refusal_8101_paused = streak_state.refusal_8101_active(account, now)
        fallback_retry = refusal_8101_paused and _automatic_refusal_retry_eligible(
            account, target_name, now, schedule_timezone=schedule_timezone,
        )
        if (platform_risk_paused or (refusal_8101_paused and not fallback_retry)) \
                and not streak_state.manual_risk_retry_active():
            return False, False
        # A QR/manual re-login supersedes an already-running browser session.
        # Explicit retries do not authorize an old session to use the new row.
        if str(account.get("login_generation") or "") != str(user.get("login_generation") or ""):
            return False, False
        if unified:
            return True, False  # the coordinator never widens into same-day refusal retry
        if bulk:
            return manual_send_bucket(account, target_name, now) == bulk, False
        before = streak_state.target_state(account, target_name, now)
        if not allow_retry:
            if refusal_retry.used_today(account, target_name, now, schedule_timezone=schedule_timezone):
                return False, False
            if before.get("status") == streak_state.STATE_FAILED_TERMINAL:
                if (not refusal_retry.rejection_precedes_today(
                            account, target_name, now, schedule_timezone=schedule_timezone,
                        )
                        and not _automatic_refusal_retry_eligible(
                            account, target_name, now, schedule_timezone=schedule_timezone,
                        )):
                    return False, False
        consume = (before.get("lastErrorCategory") == "send_rejected"
                   and not refusal_retry.rejection_precedes_today(
                       account, target_name, now, schedule_timezone=schedule_timezone,
                   )
                   and not refusal_retry.used_today(
                       account, target_name, now, schedule_timezone=schedule_timezone,
                   ))
        return True, consume

    permitted, _consume = permission(user)
    if not permitted:
        return False
    state, claimed = streak_state.claim_in_flight(
        user,
        target_name,
        run_id=effective_run_id,
        strategy="browser",
        now=now,
        allow_retry=allow_retry,
    )
    if (
        not claimed
        or
        state.get("status") != streak_state.STATE_IN_FLIGHT
        or str(state.get("runId") or "") != effective_run_id
    ):
        return False
    if fallback:
        streak_state.mark_fallback_attempted(user, target_name, now=now)

    def mutate(accounts):
        matched = streak_state.find_matching_account(accounts, user)
        if matched is None:
            return None, False
        permitted, consume = permission(matched)
        if not permitted:
            return None, False
        matched_state = streak_state.mark_in_flight(
            matched,
            target_name,
            run_id=effective_run_id,
            strategy="browser",
            now=now,
            allow_retry=allow_retry,
        )
        if (
            matched_state.get("status") != streak_state.STATE_IN_FLIGHT
            or str(matched_state.get("runId") or "") != effective_run_id
        ):
            return None, False
        if consume:
            if refusal_retry.reserve(
                    matched, target_name, now, effective_run_id,
                    schedule_timezone=schedule_timezone,
            ) is None:
                return None, False
        if fallback:
            streak_state.mark_fallback_attempted(
                matched,
                target_name,
                now=now,
            )
        return dict(matched), True

    persisted = update_user_data(mutate, force_reload=True)
    if persisted is None:
        return False
    if not bulk and refusal_retry.used_today(persisted, target_name, now, schedule_timezone=schedule_timezone):
        # The quota is consumed even if the process dies before clicking Send.
        user[refusal_retry.KEY] = dict(persisted.get(refusal_retry.KEY) or {})
        accounts = get_userData(force_reload=True)
        verified = streak_state.find_matching_account(accounts, user)
        if verified is None or not refusal_retry.used_today(
                verified, target_name, now, schedule_timezone=schedule_timezone):
            return False
        verified_state = streak_state.target_state(verified, target_name, now)
        if (verified_state.get("status") != streak_state.STATE_IN_FLIGHT
                or verified_state.get("runId") != effective_run_id):
            return False
        ref = streak_state.resolve_target_ref(verified, target_name)
        reservation = (verified.get(refusal_retry.KEY) or {}).get(ref) or {}
        if reservation.get("runId") != effective_run_id and not allow_retry:
            return False
    return True


def _persist_account_preflight(user, result, checked_at):
    record = {
        "healthy": bool(result.get("healthy")),
        "category": str(result.get("category") or ""),
        "reason": str(result.get("reason") or ""),
        "checkedAt": checked_at,
    }
    recoverable_failure_categories = set(
        streak_state.LOGIN_FAILURE_CATEGORIES
    ) | {
        "expired_cookies",
        "friend_index_stale",
        "missing_cookies",
        "network_unavailable",
    }

    def mutate(accounts):
        matched = streak_state.find_matching_account(accounts, user)
        if matched is None:
            return None, False
        matched["account_health"] = dict(record)
        if record["healthy"]:
            failure = dict(matched.get("account_failure") or {})
            if str(failure.get("category") or "") in recoverable_failure_categories:
                matched.pop("account_failure", None)
            for key in (
                "account_identity_mismatch",
                "identity_mismatch",
                "login_required",
                "needs_relogin",
            ):
                matched.pop(key, None)
        return None, True

    update_user_data(mutate, force_reload=True)
    user["account_health"] = dict(record)
    if record["healthy"]:
        failure = dict(user.get("account_failure") or {})
        if str(failure.get("category") or "") in recoverable_failure_categories:
            user.pop("account_failure", None)
        for key in (
            "account_identity_mismatch",
            "identity_mismatch",
            "login_required",
            "needs_relogin",
        ):
            user.pop(key, None)


def _prepare_protocol_fallback_users(active_config, protocol_users):
    if not protocol_users or not active_config.get("browserFallbackEnabled", True):
        return []
    now = datetime.now(timezone.utc)

    def mutate(accounts):
        fallback_users = []
        for user in protocol_users:
            matched = streak_state.find_matching_account(accounts, user)
            if matched is None:
                continue
            targets = []
            for target_name in user.get("targets") or []:
                streak_state.reconcile_account(matched, now)
                if not streak_state.fallback_eligible(matched, target_name, now):
                    continue
                targets.append(target_name)
            if targets:
                fallback = dict(matched, targets=targets)
                if "_personal_scope" in user:
                    fallback["_personal_scope"] = dict(user["_personal_scope"])
                fallback_users.append(fallback)
        return fallback_users, bool(fallback_users)

    return update_user_data(mutate, force_reload=True) or []


REPORT_STATUS_NOT_SENT_TODAY = "not_sent_today"


def _append_streak_run_report(
    run_id,
    started_at,
    active_config,
    users,
    *,
    run_status="completed",
):
    completed_at = datetime.now(timezone.utc)
    duration_ms = max(
        0,
        int((completed_at - started_at).total_seconds() * 1000),
    )
    network_route = (
        "direct"
        if not str(active_config.get("proxyAddress") or "").strip()
        else "proxy"
    )
    report_dir = Path("logs/run_reports")
    report_records = []
    for account in users or []:
        # Disabled accounts are not part of today's run: their old results must
        # not show up as today's failures in the report or its summaries.
        if not account.get("enabled", True):
            continue
        account_ref = str(
            account.get("account_ref")
            or account.get("username")
            or ""
        )
        if account_ref.isdigit():
            account_ref = friend_identity.uid_token(account_ref, "account")
        account_health = dict(account.get("account_health") or {})
        health_checked_at = parse_sent_at(account_health.get("checkedAt"), timezone.utc)
        preflight_failed = account_health.get("healthy") is False and (
            health_checked_at is None
            or streak_state.same_calendar_day(health_checked_at, completed_at)
        )
        for target_name in account.get("targets") or []:
            state = streak_state.target_state(account, target_name, completed_at)
            history_entry = streak_state.history_entry(
                account, target_name, completed_at.tzinfo
            )
            report_sent_at = parse_sent_at(history_entry.get("sentAt"), timezone.utc)
            if report_sent_at and not streak_state.same_calendar_day(report_sent_at, completed_at):
                report_sent_at = None
            if streak_state.state_is_from_today(state, completed_at):
                state_category = str(state.get("lastErrorCategory") or "")
                state_reason = str(state.get("lastErrorReason") or "")
                report_status = str(state.get("status") or "")
                state_needs_verification = state.get("needsVerification")
            else:
                # The latest state is from an earlier day: today has no result
                # for this target yet, so none of the old outcome is carried over.
                state = {
                    "targetRef": friend_identity.redact_target_ref(
                    state.get("targetRef") or ""
                ),
                    "displayName": state.get("displayName") or "",
                }
                history_entry = {}
                report_sent_at = None
                state_category = ""
                state_reason = ""
                report_status = REPORT_STATUS_NOT_SENT_TODAY
                state_needs_verification = False
            if preflight_failed:
                state_category = str(account_health.get("category") or "")
                state_reason = str(account_health.get("reason") or "")
                report_status = "account_preflight_failed"
            report_record = {
                "runId": run_id,
                "accountRef": account_ref,
                "targetRef": friend_identity.redact_target_ref(
                    state.get("targetRef") or ""
                ),
                "displayName": state.get("displayName") or target_name,
                "status": report_status,
                "strategy": state.get("strategy") or "",
                "attemptCount": state.get("attemptCount") or 0,
                "category": state_category,
                "reason": state_reason,
                "confirmationSource": state.get("confirmationSource") or "",
                "confirmationLevel": str(
                    state.get("confirmationLevel")
                    or history_entry.get("confirmationLevel")
                    or ""
                ),
                "confirmationDetail": str(
                    state.get("confirmationDetail")
                    or history_entry.get("confirmationDetail")
                    or ""
                ),
                "needsVerification": bool(
                    history_entry.get("needsVerification")
                    if state_needs_verification is None
                    else state_needs_verification
                ),
                "sentAt": report_sent_at.isoformat(timespec="seconds") if report_sent_at else "",
                "durationMs": duration_ms,
                "networkRoute": network_route,
                "runStatus": str(run_status or "completed"),
            }
            report_records.append(report_record)
            streak_state.append_run_report(
                report_record,
                path=report_dir / f"{completed_at.date().isoformat()}.jsonl",
                now=completed_at,
            )
    if not report_records:
        report_record = {
            "runId": run_id,
            "accountRef": "",
            "targetRef": "",
            "displayName": "",
            "status": str(run_status or "completed"),
            "strategy": "",
            "attemptCount": 0,
            "category": "",
            "reason": "",
            "confirmationSource": "",
            "durationMs": duration_ms,
            "networkRoute": network_route,
            "runStatus": str(run_status or "completed"),
        }
        report_records.append(report_record)
        streak_state.append_run_report(
            report_record,
            path=report_dir / f"{completed_at.date().isoformat()}.jsonl",
            now=completed_at,
        )
    if report_records:
        streak_state.update_weekly_summary(
            report_records,
            directory=report_dir,
            now=completed_at,
        )
    streak_state.prune_run_reports(report_dir, detail_days=30, now=completed_at)


def _pid_is_alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError as exc:
        if exc.errno in (errno.EPERM, errno.EACCES):
            return True
        if getattr(exc, "winerror", None) is not None:
            # Windows reports an invalid or already-exited pid with a variety of
            # winerror values (87 ERROR_INVALID_PARAMETER, 11 ERROR_BAD_FORMAT,
            # 1168 ERROR_NOT_FOUND, ...). None of them mean the process is alive.
            return False
        if exc.errno == errno.ESRCH:
            return False
        raise
    return True


# The per-account browser lock is shared with the friend refresher, which now
# drives the same persistent profile; both helpers live in core.browser.
_acquire_browser_account_lock = acquire_browser_account_lock
_release_browser_account_lock = release_browser_account_lock


def _browser_account_timeout_seconds(friend_scan_config, target_count):
    raw_value = str(os.getenv("SPARKFLOW_BROWSER_ACCOUNT_TIMEOUT_SECONDS") or "").strip()
    if raw_value:
        try:
            return max(300, int(raw_value))
        except ValueError:
            logger.warning(
                "Invalid SPARKFLOW_BROWSER_ACCOUNT_TIMEOUT_SECONDS=%r, using calculated timeout",
                raw_value,
            )

    scan_seconds = int((friend_scan_config or {}).get("maxScanSeconds") or 300)
    # Bound one account run even if Playwright or the page wedges below our selector timeouts.
    return max(900, scan_seconds + 420 + max(1, target_count) * 240)


async def run_browser_tasks(
    active_config, browser_user_data, *, run_id="", fallback=False, allow_retry=False,
):
    if active_config.get("protocolDryRun") or send_pause.should_pause_sending():
        if browser_user_data:
            _note_personal_batch(blocked=True)
        logger.info("Skipping browser sender during pause or dry run")
        return
    from core import recovery_queue
    ticket = next((user.get('_automatic_recovery') for user in browser_user_data
                   if user.get('_automatic_recovery')), None)
    if not personal_streak.unified_schedule_enabled() and not recovery_queue.allowed_now(
            datetime.now(_schedule_timezone()), day=ticket.get('day') if ticket else None):
        if browser_user_data:
            _note_personal_batch(blocked=True)
        logger.info('Skipping browser sender: daily sending protection')
        return
    if browser_user_data and not all("_personal_scope" in user for user in browser_user_data):
        groups = personal_streak.account_groups(active_config, browser_user_data, manual=True)
        if not groups or any("_personal_scope" in user for _, accounts in groups for user in accounts):
            for config, accounts in groups:
                await run_browser_tasks(config, accounts, run_id=run_id, fallback=fallback, allow_retry=allow_retry)
            return
    with using_message_config(active_config):
        return await _run_browser_tasks(active_config, browser_user_data, run_id=run_id, fallback=fallback, allow_retry=allow_retry)


async def _run_browser_tasks(
    active_config,
    browser_user_data,
    *,
    run_id="",
    fallback=False,
    allow_retry=False,
):
    if not browser_user_data:
        return

    send_strategy = _normalize_send_strategy(active_config)
    friend_scan_config = _normalize_friend_list_scan_config(active_config)
    profile_config = _normalize_persistent_profile_config(active_config)
    if profile_config["enabled"]:
        # Persistent sender profiles own the first real homepage navigation. Do
        # not launch a disposable anonymous browser merely to choose its route.
        network_mode = douyin_network_modes()[0]
    else:
        # Retain the established disposable-context preflight for legacy runs.
        try:
            network_mode = await select_douyin_network_mode(
                CREATOR_HOME_URL,
                profile_name=_account_profile_name(browser_user_data[0]),
            )
        except BrowserCapacityUnavailable as exc:
            send_run_telemetry.emit(logger, 'account_deferred',
                                    mode=send_run_telemetry.account_mode(browser_user_data[0], allow_retry, _current_run_mode()),
                                    category='browser_capacity', stage='browser_launch',
                                    capacity_reason=exc.details.get('reason'),
                                    target_count=sum(len(user.get('targets') or []) for user in browser_user_data))
            return
        except RuntimeError as exc:
            if not browser_user_data[0].get('_unified_ticket') or not str(exc).startswith('Douyin network preflight failed:'):
                raise
            user = browser_user_data[0]
            _persist_account_send_failure(user, 'network_unavailable', 'Douyin network preflight failed',
                                          datetime.now(timezone.utc).isoformat(), user.get('targets'))
            return
    logger.info("Selected Douyin task network route=%s", network_mode)
    semaphore = asyncio.Semaphore(active_config["taskCount"] if active_config["multiTask"] else 1)
    tasks = []

    if profile_config["enabled"]:
        logger.info(
            "Browser sender persistent profiles enabled root=%s seedCookiesWhenEmpty=%s syncStoredCookiesBeforeRun=%s refreshStoredCookiesAfterLogin=%s",
            profile_config["root"],
            profile_config["seedCookiesWhenEmpty"],
            profile_config["syncStoredCookiesBeforeRun"],
            profile_config["refreshStoredCookiesAfterLogin"],
        )
        for user in browser_user_data:
            logger.info(
                "Using persistent browser sender for user=%s targetCount=%s",
                user.get("username", "unknown"),
                len(user["targets"]),
            )
            tasks.append(
                do_user_task(
                    None,
                    user,
                    semaphore,
                    send_strategy,
                    profile_config,
                    friend_scan_config,
                    network_mode,
                    run_id=run_id,
                    fallback=fallback,
                    allow_retry=allow_retry,
                )
            )
        await asyncio.gather(*tasks)
        return

    for user in browser_user_data:
        logger.info(
            "Using browser sender for user=%s targetCount=%s",
            user.get("username", "unknown"),
            len(user["targets"]),
        )
        tasks.append(
            do_user_task(
                None,
                user,
                semaphore,
                send_strategy,
                profile_config,
                friend_scan_config,
                network_mode,
                run_id=run_id,
                fallback=fallback,
                allow_retry=allow_retry,
            )
        )

    await asyncio.gather(*tasks)


async def do_user_task(
    browser,
    user,
    semaphore,
    send_strategy,
    profile_config,
    friend_scan_config,
    network_mode,
    *,
    run_id="",
    fallback=False,
    allow_retry=False,
):
    async with semaphore:
        telemetry_mode = send_run_telemetry.account_mode(user, allow_retry, _current_run_mode())
        if send_pause.should_pause_sending():
            _note_personal_batch(blocked=True)
            send_run_telemetry.emit(logger, 'account_skipped', mode=telemetry_mode, category='sending_paused')
            return
        if not personal_streak.authorized(user):
            logger.info("Skipping account because its personal sending authorization changed")
            send_run_telemetry.emit(logger, 'account_skipped', mode=telemetry_mode, category='personal_authorization_changed')
            return
        account_name = user.get("username", "unknown")
        lock_key = _account_profile_name(user)
        if lock_key in _BLOCKED_BROWSER_LOCKS:
            _note_personal_batch(blocked=True)
            logger.error("Browser account blocked: previous cleanup is unproven")
            send_run_telemetry.emit(logger, 'account_skipped', mode=telemetry_mode, category='browser_cleanup_blocked')
            return
        account_lock_handle = None
        account_lock_path = None
        account_lock_token = None
        session_state = {"cleanup_complete": True}
        operation_tasks = set()
        owner_token = _BROWSER_OPERATION_OWNER.set(operation_tasks)
        try:
            # A busy profile must not stall every other account in this round.
            automatic = bool(user.get('_unified_ticket'))
            try:
                account_lock_handle, account_lock_path, account_lock_token = (
                    await _acquire_browser_account_lock(user, account_name, wait_seconds=0)
                    if automatic else await _acquire_browser_account_lock(user, account_name)
                )
            except RuntimeError as exc:
                if automatic and str(exc).startswith('timed out waiting for browser account lock'):
                    logger.info('Busy browser, deferring account until next scheduled batch')
                    return
                raise
            timeout_seconds = _browser_account_timeout_seconds(
                friend_scan_config,
                len(user.get("targets") or []),
            )
            logger.info(
                "Account %s browser sender timeout guard is %ss",
                account_name,
                timeout_seconds,
            )
            route_modes = (network_mode,)
            if profile_config["enabled"]:
                configured_modes = tuple(douyin_network_modes())
                try:
                    first_index = configured_modes.index(network_mode)
                except ValueError:
                    first_index = len(configured_modes)
                # Sender route fallback is one bounded retry, never a route loop.
                route_modes = configured_modes[first_index:first_index + 2] or (network_mode,)
            if user.get('_unified_ticket'):
                from core import unified_schedule
                ticket = user['_unified_ticket']
                remaining = (ticket['dispatch_until'] - unified_schedule.clock()).total_seconds()
                if remaining <= 0:
                    return
                timeout_seconds = min(timeout_seconds, remaining)
            account_deadline = asyncio.get_running_loop().time() + timeout_seconds
            for route_index, active_network_mode in enumerate(route_modes):
                remaining_seconds = account_deadline - asyncio.get_running_loop().time()
                if remaining_seconds <= 0:
                    _record_browser_stage_failure(
                        user, BrowserStageTimeout("whole_account"), user.get("targets") or [])
                    break
                try:
                    await _run_browser_stage(
                        "whole_account",
                        _do_user_task_locked(
                            browser,
                            user,
                            send_strategy,
                            profile_config,
                            friend_scan_config,
                            account_name,
                            active_network_mode,
                            run_id=run_id,
                            fallback=fallback,
                            allow_retry=allow_retry,
                            _session_state=session_state,
                            _allow_pre_dispatch_route_fallback=(
                                profile_config["enabled"] and route_index == 0
                                and len(route_modes) > 1
                            ),
                        ),
                        timeout_seconds=remaining_seconds,
                        cancel_grace_seconds=3 * (BROWSER_CLEANUP_TIMEOUT_SECONDS + 1.0) + 2,
                    )
                    break
                except _PreDispatchNetworkRouteFallback:
                    # _do_user_task_locked's finally closes the old profile first.
                    # Do not reopen while its cleanup or owned readers remain unsure.
                    if not _route_reopen_cleanup_proven(session_state, operation_tasks):
                        logger.error("Skipping sender route fallback: prior profile cleanup is unproven")
                        break
                    logger.info(
                        "Retrying persistent sender profile on fallback route=%s",
                        route_modes[route_index + 1],
                    )
                    continue
                except BrowserStageTimeout as exc:
                    # Never replace in-flight/unknown or confirmed target outcomes.
                    _record_browser_stage_failure(user, exc, user.get("targets") or [])
                    break
                except BrowserCapacityUnavailable as exc:
                    # No send was attempted; keep the queue due for the next tick.
                    send_run_telemetry.emit(logger, 'account_deferred', mode=telemetry_mode,
                                            category='browser_capacity', stage='browser_launch',
                                            capacity_reason=exc.details.get('reason'),
                                            target_count=len(user.get('targets') or []))
                    break
                except Exception as exc:
                    if classify_browser_failure("browser_launch", exc) != "browser_resource_unavailable":
                        raise
                    _persist_account_send_failure(
                        user, "browser_resource_unavailable", str(exc),
                        datetime.now(timezone.utc).isoformat(timespec="seconds"),
                        _browser_not_started_targets(user, user.get("targets") or []))
                    break
        finally:
            _BROWSER_OPERATION_OWNER.reset(owner_token)
            if account_lock_handle is not None:
                if session_state["cleanup_complete"] and not any(not t.done() for t in operation_tasks):
                    _release_browser_account_lock(
                        account_lock_handle, account_lock_path, account_lock_token, account_name)
                else:
                    _BLOCKED_BROWSER_LOCKS[lock_key] = (
                        account_lock_handle, account_lock_path, account_lock_token)
                    _persist_account_send_failure(
                        user, "browser_cleanup_blocked", "browser cleanup not proven complete",
                        datetime.now(timezone.utc).isoformat(timespec="seconds"),
                        _browser_not_started_targets(user, user.get("targets") or []))


async def _do_user_task_locked(
    browser,
    user,
    send_strategy,
    profile_config,
    friend_scan_config,
    account_name,
    network_mode,
    *,
    run_id="",
    fallback=False,
    allow_retry=False,
    _session_state=None,
    _allow_pre_dispatch_route_fallback=False,
):
    session_state = _session_state if _session_state is not None else {}
    session_state["cleanup_complete"] = True
    cookies = user["cookies"]
    targets = _dedupe_group_target_aliases(
        _ordered_targets_for_run(user["targets"], send_strategy)
    )
    start_delay = _random_delay_seconds(
        send_strategy,
        "accountStartDelaySecondsMin",
        "accountStartDelaySecondsMax",
    )
    await _sleep_with_log(start_delay, "Delaying browser sender start", account_name)

    # Recheck the durable ledger under the lock immediately before launch.
    latest = _find_matching_account(get_userData(force_reload=True), user)
    eligibility_account = latest if latest is not None else user
    if (not session_check.current_sender(eligibility_account, user)
            or eligibility_account.get("browser_cleanup_blocked")
            or (eligibility_account.get("account_failure") or {}).get("category") == "browser_cleanup_blocked"):
        _note_personal_batch(blocked=True)
        return
    if (not user.get('_unified_ticket') and not _manual_bulk_mode() and not allow_retry
            and _account_paused_by_failure_today(eligibility_account, datetime.now(_schedule_timezone()))):
        _note_personal_batch(blocked=True)
        send_run_telemetry.emit(logger, 'account_skipped', mode=send_run_telemetry.account_mode(user, allow_retry, _current_run_mode()), category='account_cooldown', stage='browser_launch')
        return
    targets = _browser_prelaunch_targets(
        eligibility_account, targets, allow_retry, scope_user=user
    )
    if not targets:
        logger.info("Skipping browser launch: dispatch eligibility guard denied all targets")
        send_run_telemetry.emit(logger, 'account_skipped', mode=send_run_telemetry.account_mode(user, allow_retry, _current_run_mode()), category='dispatch_ineligible', stage='browser_launch')
        return

    owned_playwright = None
    owned_browser = None
    profile_dir = None
    context = None
    cookie_session = None
    cookie_export_safe = False
    session_state["cleanup_complete"] = False
    session_state["launch_pending"] = True
    try:
        if profile_config["enabled"]:
            owned_playwright, context, profile_dir = await get_persistent_browser_context(
                _account_profile_name(user),
                root=profile_config["root"],
                network_mode=network_mode,
                service_workers="block",
            )
            session_state["launch_pending"] = False
            logger.info("Opened persistent browser profile for %s at %s", account_name, profile_dir)
            cookie_session = await _run_browser_stage(
                "seed_cookies", prepare_profile_cookies(context, user, profile_config, profile_dir))
            _adopt_cookie_session_snapshot(user, cookie_session)
        else:
            owned_playwright, owned_browser = await get_browser(
                network_mode=network_mode,
                profile_name=_account_profile_name(user),
            )
            browser = owned_browser
            context = await browser.new_context(service_workers="block")

        session_state["launch_pending"] = False
        context.set_default_navigation_timeout(120000)
        context.set_default_timeout(120000)
    except BaseException as exc:
        if isinstance(exc, BrowserCapacityUnavailable) and all(
                handle is None for handle in (context, owned_browser, owned_playwright)):
            # Admission denial is proved prelaunch, not uncertain browser cleanup.
            session_state['launch_pending'] = False
        await _cleanup_browser_session(
            None, context, owned_playwright, session_state, browser=owned_browser
        )
        raise
    yielded_targets = set()
    group_scan_errors = []
    persisted_group_error_targets = set()
    failed_selection_targets = set()
    page = None
    uid_collector = None
    session_diagnostics = None
    action_gate = None
    identity_gate = None
    home_navigation = {"tracking": False, "committed": False, "completed": False}

    def note_home_commit(_frame):
        home_navigation["committed"] = True

    try:
        # Create the one-shot gate before navigation, then scope its route to
        # this sender page only. A fresh key correlates the in-memory refresh
        # with the final protobuf without persisting identity values.
        identity_gate = identity_security.IdentitySecurityGate(
            context, key=os.urandom(32)
        )
        page = await _run_browser_stage("new_page", context.new_page())
        await _run_browser_stage("install_identity_gate", identity_gate.install(page))
        # Observe startup/navigation faults too, before any visit or target scan.
        # The separate attempt collector/receipt and all send guards stay intact.
        from core.send_diagnostics import attach_passive_send_diagnostics
        session_diagnostics = attach_passive_send_diagnostics(page)
        action_gate = action_report_gate.attach(page)
        await _run_browser_stage("attach_session_console", session_diagnostics.enable_cdp_console())
        # Passively read the friend uids the chat page requests by itself; no
        # request is built or replayed here.
        uid_collector = friend_identity.UserDetailCollector(account_name, purpose="send").attach(page)
        try:
            try:
                page.on("framenavigated", note_home_commit)
                home_navigation["tracking"] = True
            except Exception:
                # Without a commit monitor normal navigation remains possible,
                # but a failure must never authorize reopening on another route.
                pass
            try:
                await _navigate_with_retries(
                    "open creator home",
                    page.goto,
                    retries=3,
                    delay=5,
                    url=CREATOR_HOME_URL,
                )
                home_navigation["completed"] = True
            finally:
                if home_navigation["tracking"]:
                    try:
                        page.remove_listener("framenavigated", note_home_commit)
                    except Exception:
                        home_navigation["tracking"] = False
            if not profile_config["enabled"]:
                await _run_browser_stage("seed_cookies", context.add_cookies(cookies))
            await _navigate_with_retries(
                "open chat page",
                page.goto,
                retries=3,
                delay=5,
                url=CREATOR_CHAT_URL,
            )
            from core import recovery_queue
            if recovery_queue.enabled():
                from core.page_readiness import ensure_chat_page_ready
                await ensure_chat_page_ready(page, account_name)
            await asyncio.sleep(3)
            await _run_browser_stage("login_check", ensure_not_login_required(page, account_name, "open_chat_page"))
            # One identity check for this session, before any target lookup or cookie publication.
            await _run_browser_stage("account_identity", session_check.verify_browser(context, user), timeout_seconds=18)
            if not await asyncio.to_thread(_record_verified_browser, user):
                logger.warning("Account changed or blocked during browser login check")
                return
            cookie_export_safe = True
            if profile_config["enabled"] and profile_config["refreshStoredCookiesAfterLogin"]:
                await _run_browser_stage("refresh_cookies", refresh_stored_cookies_from_profile(
                    context, user, account_name, cookie_session=cookie_session))
        except Exception as exc:
            cookie_export_safe = False
            if (_allow_pre_dispatch_route_fallback
                    and _is_pre_dispatch_network_failure(page, exc, home_navigation)):
                # This leaves the target loop and every send/Enter guard untouched;
                # the enclosing locked attempt closes this profile before retrying.
                raise _PreDispatchNetworkRouteFallback() from exc
            attempted_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
            category = classify_browser_failure("open_chat_page", exc)
            reason = str(exc)
            logger.exception("Account %s failed before target delivery", account_name)
            if _is_account_level_failure_category(category):
                _persist_account_send_failure(user, category, reason, attempted_at, targets)
            else:
                for target_name in targets:
                    _persist_browser_send_failure(user, target_name, "", category, reason, attempted_at)
            return

        logger.info("Account %s started the message flow", account_name)
        telemetry_key = send_attempt_telemetry.open_key()
        telemetry_session = uuid.uuid4().hex if telemetry_key is not None else ""
        telemetry_sequence = 0
        try:
            index_targets = targets
            last_message = ""
            schedule_now = datetime.now(_schedule_timezone())
            if not _friend_index_complete_today(user, schedule_now):
                index_targets = list(user.get("targets") or targets)
                logger.info(
                    "Account %s will refresh today's friend index while delivering targetCount=%s",
                    account_name,
                    len(targets),
                )
            picker_cleanup_failed = False
            async for target_name in _bounded_target_scan(_scan_delivery_targets(
                page,
                user,
                account_name,
                targets,
                friend_scan_config,
                index_targets=index_targets,
                uid_collector=uid_collector,
                group_scan_errors=group_scan_errors,
                failed_selection_targets=failed_selection_targets,
            ), max(30, float(friend_scan_config.get("maxScanSeconds") or 300)),
                    stop=lambda: picker_cleanup_failed):
                if user.get('_unified_ticket'):
                    from core import unified_schedule
                    if not unified_schedule.begin_target(user, target_name):
                        return
                if not personal_streak.authorized(user):
                    logger.info("Stopping account because its personal sending authorization changed")
                    return
                yielded_targets.add(target_name)
                message = ""
                chat_input = None
                last_own_message_before = None
                send_receipt = {}
                group_guard_required = False
                saas_editor_input = False
                emoji_label = None
                emoji_picker_open = False
                im_observer_summary = None
                bound_id = None
                telemetry_sequence += 1
                telemetry_time = datetime.now(timezone.utc) if telemetry_key is not None else None
                telemetry_enter = False
                telemetry_echo = None
                telemetry_summary = None
                telemetry_error = None
                telemetry_preflight = None
                telemetry_postcheck = None
                telemetry_response_ms = None
                telemetry_diag_before = None
                try:
                    await _run_browser_stage("debug_selected", save_debug_artifacts(page, account_name, target_name, "selected-friend"))
                    chat_input, selector_used = await _run_browser_stage("locate_chat_input", locate_chat_input(page))
                    saas_editor_input = selector_used == _SAAS_CHAT_INPUT_SELECTOR
                    logger.info("Using chat input selector %s for %s/%s", selector_used, account_name, target_name)
                    target_kind = parse_chat_target(target_name)[0]
                    if target_kind != "group":
                        await _require_friend_chat(page, user, target_name, wait=True)
                    feedback_before = await _run_browser_stage(
                        "visible_ui_feedback", send_diagnostics.visible_ui_feedback(page))
                    if session_diagnostics is not None:
                        try:
                            telemetry_diag_before = session_diagnostics.snapshot()
                        except Exception:
                            telemetry_diag_before = None
                    telemetry_preflight = {
                        "friend_binding_complete": bool(
                            target_kind == "group" or streak_state.target_uid_binding(user, target_name)),
                        "conversation_verified": True,
                        "login_prompt_absent": not bool(feedback_before.get("login")),
                        "ui_restriction": bool(feedback_before.get("restriction")),
                        "ui_verification": bool(feedback_before.get("verification")),
                    }

                    previous_entry = streak_state.history_entry(user, target_name, schedule_now.tzinfo)
                    previous_message = str(previous_entry.get("message") or "")
                    message = build_message(previous_message=previous_message, last_message=last_message)
                    last_message = message
                    if interactive_emoji.configured(current_message_config() or {}):
                        emoji_label = interactive_emoji.label_for(message)
                    if emoji_label:
                        if (not saas_editor_input or
                                (parse_chat_target(target_name)[0] == 'group'
                                 and not get_bound_group_conversation_id(user, target_name))):
                            raise interactive_emoji.EmojiUnavailable()
                        if await _run_browser_stage('emoji_check_editor', saas_editor.read_state(chat_input)) != 'empty':
                            raise interactive_emoji.EmojiUnavailable()
                        emoji_picker_open = True
                        if not await _run_browser_stage('emoji_open_picker', interactive_emoji.open_picker(page, chat_input)):
                            raise interactive_emoji.EmojiUnavailable()
                    logger.info(
                        "Prepared message for %s/%s length=%s previousMatch=%s",
                        account_name,
                        target_name,
                        len(message),
                        bool(previous_message and previous_message == message),
                    )
                    if not emoji_label:
                        last_own_message_before = await _run_browser_stage("last_message_read", snapshot_last_own_message(
                            page,
                            chat_input=chat_input,
                        ))
                    logger.info(
                        "Last own message before send for %s/%s length=%s",
                        account_name,
                        target_name,
                        len((last_own_message_before or {}).get("text", "")),
                    )

                    # Force-refresh official identity material before claiming
                    # the durable send lease. A verification challenge therefore
                    # leaves this target wholly unattempted and records zero Enter.
                    identity_meta = await _run_browser_stage(
                        "identity_security_refresh",
                        identity_gate.refresh(page),
                        timeout_seconds=20,
                    )
                    logger.info(
                        "Identity security refresh for %s/%s token=%s device=%s aid=%s",
                        account_name,
                        target_name,
                        identity_meta.get("tokenPresent") is True,
                        identity_meta.get("deviceShape"),
                        identity_meta.get("aid"),
                    )

                    ensure_browser_resources("session")
                    started = _mark_browser_target_in_flight(
                        user,
                        target_name,
                        run_id=run_id,
                        fallback=fallback,
                        allow_retry=allow_retry,
                    )
                    if not started:
                        logger.info(
                            "Skipping browser send for %s/%s: dispatch guard denied (confirmation, retry eligibility, quota or persistence check)",
                            account_name,
                            target_name,
                        )
                        continue
                    if not emoji_label:
                        await _type_browser_message_checked(chat_input, message, saas_editor_input=saas_editor_input)
                        await _run_browser_stage("debug_typed", save_debug_artifacts(page, account_name, target_name, "typed-message"))

                    # Native stickers can bypass the text endpoint. Listen for a
                    # refusal if available, but never require CDP to open the picker.
                    dispatch_window = asyncio.Event()
                    observe = start_im_send_observer(
                        page, account_name, target_name, projection_key=telemetry_key,
                        dispatch_window=dispatch_window,
                    )
                    im_observer_summary = await _run_browser_stage('start_observer', observe)
                    # Baseline the failure indicator while the message is still
                    # sitting in the input: anything on the page now predates
                    # this send and must not veto the confirmation below.
                    pre_send_indicator = await _run_browser_stage("failure_indicator", _detect_send_failure_indicator(page))
                    if not _browser_login_generation_current(user):
                        cookie_export_safe = False
                        logger.info("Stopping old browser session: saved login changed before Enter")
                        return
                    if parse_chat_target(target_name)[0] == "group":
                        bound_id = get_bound_group_conversation_id(user, target_name)
                        if bound_id:
                            verified, verify_reason = await _run_browser_stage("verify_group_identity", _verify_open_group_conversation(page, chat_input, bound_id))
                            if not verified:
                                try:
                                    await _run_browser_stage("clear_input", chat_input.fill(""))
                                except BrowserStageTimeout:
                                    raise
                                except Exception:
                                    pass
                                raise RuntimeError(f"group_identity_unavailable before barrier: {verify_reason}")
                        # A barrier write may have succeeded even if its readback fails.
                        # From here on a blocked run must not reopen the whole batch.
                        _note_personal_batch(attempted=True)
                        if not _persist_browser_pre_enter_unknown(
                            user,
                            target_name,
                            message,
                            datetime.now(timezone.utc).isoformat(timespec="seconds"),
                        ):
                            # No Enter was dispatched, so do not turn a storage
                            # outage into a retryable post-send outcome. Stop this
                            # account until its durable ledger is available.
                            _note_personal_batch(blocked=True)
                            logger.error(
                                "Aborting account %s before Enter: group resend barrier could not be persisted for %s",
                                account_name,
                                target_name,
                            )
                            return
                        if bound_id:
                            verified, verify_reason = await _run_browser_stage("verify_group_identity", _verify_open_group_conversation(page, chat_input, bound_id))
                            if not verified:
                                try:
                                    await _run_browser_stage("clear_input", chat_input.fill(""))
                                except BrowserStageTimeout:
                                    raise
                                except Exception:
                                    pass
                                raise RuntimeError(f"group_identity_unavailable before Enter: {verify_reason}")
                    if not personal_streak.authorized(user):
                        if not emoji_label:
                            await chat_input.fill("")
                        logger.info("Stopping before send because personal authorization changed")
                        return
                    if not user.get('_unified_ticket') and not personal_streak.within_send_window(user):
                        if not emoji_label:
                            await chat_input.fill("")
                        logger.info("Stopping before send because the personal end time has passed")
                        return
                    if parse_chat_target(target_name)[0] != "group":
                        # Friends need the same durable unknown-outcome barrier:
                        # an in-flight lease alone becomes retryable on expiry.
                        # A barrier write may have succeeded even if its readback fails.
                        # From here on a blocked run must not reopen the whole batch.
                        _note_personal_batch(attempted=True)
                        if not _persist_browser_pre_enter_unknown(
                            user, target_name, message,
                            datetime.now(timezone.utc).isoformat(timespec="seconds"),
                        ):
                            _note_personal_batch(blocked=True)
                            logger.error("Aborting before Enter: durable resend barrier unavailable")
                            return
                    if not emoji_label and parse_chat_target(target_name)[0] == "group" and (
                            selector_used == _SAAS_CHAT_INPUT_SELECTOR or await im_ui.is_saas_ui(page)):
                        # A proven SaaS editor must not lose its guard merely
                        # because navigation removed the shell after locating it.
                        # Arm before all remaining awaits. The capture listener
                        # rechecks current identity synchronously at keydown.
                        group_guard_required = True
                        armed, reason = await _run_browser_stage(
                            "group_arm", saas_group_guard.arm_enter(page, chat_input, bound_id))
                        if not armed:
                            raise friend_chat_guard.FriendIdentityError(
                                "group_identity_unavailable: " + reason,
                                category="group_identity_unavailable")
                    if action_gate is not None:
                        gate_result = await _run_browser_stage("action_report_gate", action_gate.ensure_before_enter())
                        logger.info(
                            "Action report gate for %s/%s status=%s waited_ms=%s reports=%s",
                            account_name,
                            target_name,
                            gate_result.get("status"),
                            gate_result.get("waited_ms"),
                            gate_result.get("reports"),
                        )
                    if not emoji_label and not _browser_login_generation_current(user):
                        cookie_export_safe = False
                        return
                    confirmation_context = {}
                    dispatch_ms = None
                    if saas_editor_input and not emoji_label:
                        state = await _run_browser_stage('input_before_dispatch', saas_editor.read_state(chat_input, message))
                        if state != 'expected':
                            raise RuntimeError('input_mismatch_before_dispatch')
                        dispatch_ms = time.time_ns() // 1_000_000
                        confirmation_context['saas_since_ms'] = dispatch_ms
                    emoji_socket_before = None
                    if emoji_label:
                        from core import receipt_recheck
                        emoji_before = await _run_browser_stage(
                            "emoji_baseline", receipt_recheck.native_snapshot(page))
                        if session_diagnostics is not None:
                            try:
                                emoji_socket_before = session_diagnostics.im_socket_counts()
                            except Exception:
                                pass  # Diagnostics never fence or authorize dispatch.
                        logger.info('Selecting native interactive emoji for %s/%s', account_name, target_name)
                    else:
                        logger.info('Pressing Enter to send message for %s/%s', account_name, target_name)
                    # Do not infer 'not attempted' from a missing response or
                    # diagnostics. The upcoming dispatch can be ambiguous.
                    if dispatch_ms is None:
                        dispatch_ms = time.time_ns() // 1_000_000
                    _note_personal_batch(attempted=True)
                    telemetry_enter = True
                    if telemetry_key is not None:
                        telemetry_time = datetime.now(timezone.utc)
                    # This is the final awaited recipient proof. The identity
                    # request gate is armed synchronously afterwards and the
                    # Enter/native-item dispatch is the next awaited operation.
                    if parse_chat_target(target_name)[0] == "group" and bound_id:
                        verified, verify_reason = await _run_browser_stage(
                            "verify_group_identity_final",
                            _verify_open_group_conversation(page, chat_input, bound_id),
                        )
                        if not verified:
                            raise RuntimeError(
                                f"group_identity_unavailable before dispatch: {verify_reason}"
                            )
                    elif parse_chat_target(target_name)[0] != "group" and not emoji_label:
                        await _require_friend_chat(page, user, target_name, arm=True)
                    identity_gate.arm()
                    dispatch_window.set()
                    dispatch = (_dispatch_browser_emoji_if_current(user, page, chat_input, target_name, bound_id, emoji_label)
                                if emoji_label else _dispatch_browser_enter_if_current(user, chat_input, target_name))
                    dispatch_stage = 'dispatch_emoji' if emoji_label else 'dispatch_enter'
                    if not await _run_browser_stage(dispatch_stage, dispatch):
                        # The durable pre-Enter barrier has already been written.
                        # Keep the outcome conservative rather than replaying.
                        _note_personal_batch(blocked=True)
                        telemetry_enter = False
                        cookie_export_safe = False
                        logger.info("Stopping old browser session: saved login changed at dispatch")
                        return
                    if (not emoji_label and parse_chat_target(target_name)[0] != "group"
                            and friend_chat_guard.guard_enabled()):
                        allowed = await _run_browser_stage("friend_dispatch_guard", friend_chat_guard.dispatch_was_allowed(page))
                        if not allowed:
                            raise friend_chat_guard.FriendIdentityError('friend_identity_unavailable: Enter blocked at dispatch')

                    if group_guard_required:
                        allowed = await _run_browser_stage(
                            "group_dispatch_guard", saas_group_guard.dispatch_was_allowed(page))
                        if not allowed:
                            raise friend_chat_guard.FriendIdentityError(
                                "group_identity_unavailable: Enter blocked at dispatch",
                                category="group_identity_unavailable")
                    if emoji_label:
                        # Only evaluate the native bubble after checking explicit refusals.
                        sent_ok, detail = False, 'interactive_emoji_awaiting_evidence'
                    else:
                        sent_ok, detail = await _run_browser_stage('confirm_message', confirm_message_sent(
                            page, chat_input, message, before_snapshot=last_own_message_before,
                            before_indicator=pre_send_indicator, **confirmation_context,
                        ))
                    telemetry_echo = None if emoji_label else sent_ok
                    if telemetry_time is not None:
                        telemetry_response_ms = max(
                            0, min(int((datetime.now(timezone.utc) - telemetry_time).total_seconds() * 1000), 300000))
                    if emoji_label:
                        # A completed DOM click is not proof that the page called
                        # its IM sender. Give any explicit refusal time to arrive.
                        im_summary = await _run_browser_stage(
                            "read_observer", im_observer_summary(extra_wait_seconds=interactive_emoji.RECEIPT_WAIT_SECONDS))
                        passive = im_summary.get('passive_diagnostics') or {}
                        if emoji_socket_before is not None:
                            try:
                                socket_after = session_diagnostics.im_socket_counts()
                                logger.info('Native emoji IM socket activity after click: %s',
                                            {key: value - emoji_socket_before[key] for key, value in socket_after.items()})
                            except Exception:
                                pass  # Diagnostic faults must not change the receipt verdict.
                        logger.info(
                            "Native emoji attempt: click_returned=true observation=%s wait_budget_s=%d "
                            "context_send_failures=%d sdk_warnings=%d page_errors=%d observer_error=%s",
                            interactive_emoji.observation_stage(im_summary), interactive_emoji.RECEIPT_WAIT_SECONDS,
                            passive.get('context_send_failures', 0), passive.get('sdk_warnings', 0),
                            passive.get('page_errors', 0), bool(im_summary.get('error')),
                        )
                    else:
                        im_summary = await _run_browser_stage("read_observer", im_observer_summary())
                    telemetry_summary = im_summary
                    passive_summary = im_summary.get("passive_diagnostics") or {}
                    before_history = (telemetry_diag_before or {}).get("context_history_responses", 0)
                    after_history = passive_summary.get("context_history_responses", 0)
                    telemetry_postcheck = {
                        "history_response_delta": max(0, int(after_history) - int(before_history)),
                        "history_response_observed": int(after_history) > int(before_history),
                        "page_echo_after_rejection": bool(sent_ok),
                    }
                    if session_diagnostics is not None:
                        try:
                            socket_now = session_diagnostics.im_socket_counts()
                            telemetry_postcheck.update({
                                "ws_inbound_delta": int(socket_now.get("im_socket_inbound_frames", 0)),
                                "ws_outbound_delta": int(socket_now.get("im_socket_outbound_frames", 0)),
                            })
                        except Exception:
                            pass
                    logger.info(
                        "IM send observer summary for %s/%s: request=%s response=%s events=%s error=%s",
                        account_name,
                        target_name,
                        im_summary.get("send_request_seen"),
                        im_summary.get("send_response_seen"),
                        im_summary.get("events"),
                        im_summary.get("error", ""),
                    )
                    send_receipt = im_summary.get("send_receipt") or {}
                    server_ok = bool(send_receipt.get("ok"))
                    if streak_state.receipt_is_strong(send_receipt):
                        send_run_telemetry.note('platform_accepted')
                    elif _receipt_rejection(send_receipt):
                        send_run_telemetry.note('explicit_rejection')
                    else:
                        send_run_telemetry.note('no_strong_receipt')
                    detail = (
                        f"{detail}; im_observer request={im_summary.get('send_request_seen')} "
                        f"response={im_summary.get('send_response_seen')} serverOk={server_ok} "
                        f"logid={send_receipt.get('logid', '')} reason={send_receipt.get('reason', '')}"
                    )
                    if streak_state.platform_refusal(send_receipt):
                        raise BrowserSendRejected("platform risk 8610", _receipt_rejection(send_receipt))
                    if not user.get('_unified_ticket'):
                        await _run_browser_stage("debug_after_send", save_debug_artifacts(page, account_name, target_name, "after-send"))

                    observation = None
                    if emoji_label:
                        rejection = _receipt_rejection(send_receipt)
                        if rejection:
                            raise BrowserSendRejected('server refused the interactive emoji; ' + detail, rejection)
                        ambiguous = im_summary.get('ambiguous_send') or send_receipt.get('reason')
                        if not ambiguous:
                            try:
                                observation = await _run_browser_stage(
                                    'emoji_after_click', _observe_native_bubble(
                                        page, chat_input, user, target_name, bound_id, emoji_label,
                                        emoji_before, dispatch_ms, pre_send_indicator, send_receipt),
                                    timeout_seconds=5)
                            except (BrowserStageTimeout, PlaywrightError, friend_chat_guard.FriendIdentityError):
                                # Lost page evidence cannot invalidate an accepted receipt.
                                logger.info('Native bubble observation unavailable')
                        sent_ok = receipt_recheck.native_receipt_matches(observation, send_receipt)
                        telemetry_echo = bool(observation)
                        detail = 'native_emoji_matched' if sent_ok else 'native_emoji_unverified'
                    if emoji_label and (ambiguous or not im_summary.get('enabled')
                                        or not streak_state.receipt_is_strong(send_receipt)):
                        _record_native_pending(user, target_name, message, dispatch_ms, observation)
                        logger.info("Native emoji pending verification, new own bubble=%s", bool(observation))
                        await _sleep_with_log(_random_delay_seconds(
                            send_strategy, "messageIntervalSecondsMin", "messageIntervalSecondsMax"),
                            "Delaying next browser message", account_name)
                        continue
                    if im_summary.get("enabled"):
                        if not im_summary.get("send_request_seen"):
                            raise RuntimeError(f"server send request was not observed; {detail}")
                        if not im_summary.get("send_response_seen"):
                            raise RuntimeError(f"server send response was not observed; {detail}")
                        rejection = _receipt_rejection(send_receipt)
                        if rejection:
                            raise BrowserSendRejected(
                                "server refused the message "
                                f"({rejection.get('key')}={rejection.get('value')}); {detail}",
                                rejection,
                            )
                        if not server_ok:
                            raise RuntimeError(f"server send receipt rejected; {detail}")
                    elif not sent_ok:
                        raise RuntimeError(detail)

                    logger.info("Browser send evidence for %s/%s: %s", account_name, target_name, detail)
                    persisted_sent_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
                    _persist_browser_send_success(
                        user,
                        target_name,
                        message,
                        persisted_sent_at,
                        server_receipt=send_receipt,
                        # The observer proves the server accepted the message; the
                        # own-message bubble count proves the page rendered it. With
                        # the observer enabled only the former was required, so a
                        # receipt without a visible bubble used to count as success.
                        dom_bubble_seen=bool(sent_ok),
                        original_sent_at=persisted_sent_at,
                        baseline_client_id=(last_own_message_before or {}).get("clientId"),
                        baseline_created_ms=(last_own_message_before or {}).get("createdMs"),
                        dispatch_ms=dispatch_ms,
                        receipt_emoji=emoji_label,
                        native_observation=observation,
                    )
                    interval = _random_delay_seconds(
                        send_strategy,
                        "messageIntervalSecondsMin",
                        "messageIntervalSecondsMax",
                    )
                    await _sleep_with_log(interval, "Delaying next browser message", account_name)
                except (BrowserStageTimeout, BrowserResourceUnavailable,
                        identity_security.IdentitySecurityError,
                        friend_chat_guard.FriendIdentityError) as exc:
                    telemetry_error = getattr(exc, "category", None)
                    # No recovery browser probes after a wedged stage or an
                    # identity mismatch, and never continue to another target.
                    try:
                        await _run_browser_stage(
                            "friend_disarm",
                            friend_chat_guard.disarm(page),
                            timeout_seconds=BROWSER_CLEANUP_TIMEOUT_SECONDS,
                        )
                    except Exception:
                        pass
                    raise
                except Exception as exc:
                    # A page error after Enter must not discard an explicit refusal.
                    if telemetry_enter and im_observer_summary is not None and telemetry_summary is None:
                        telemetry_summary = await _run_browser_stage(
                            "read_observer", im_observer_summary(extra_wait_seconds=0))
                        send_receipt = telemetry_summary.get("send_receipt") or {}
                        rejection = _receipt_rejection(send_receipt)
                        if rejection:
                            exc = BrowserSendRejected("Server refused the message during dispatch", rejection)
                    sent_ok = False
                    detail = ""
                    # The legacy recovery heuristic does not have a pre-Enter
                    # time boundary or the SaaS model evidence. Keep its absence
                    # from promoting an unrelated bubble or bypassing the receipt.
                    if message and not emoji_label and not saas_editor_input and not isinstance(exc, BrowserSendRejected):
                        sent_ok, detail = await _run_browser_stage("recover_evidence", detect_message_already_sent(
                            page,
                            chat_input,
                            message,
                            before_snapshot=last_own_message_before,
                        ))
                    if _should_persist_recovered_browser_evidence(
                        sent_ok,
                        exc,
                    ):
                        telemetry_echo = True
                        logger.warning(
                            "Recovered send outcome for %s/%s after failure: %s",
                            account_name,
                            target_name,
                            detail,
                        )
                        verified_at = datetime.now(timezone.utc).isoformat(
                            timespec="seconds"
                        )
                        if streak_state.receipt_is_strong(send_receipt):
                            _persist_browser_recovery_outcome(
                                user,
                                target_name,
                                message,
                                verified_at,
                                detail=detail,
                                server_receipt=send_receipt,
                            )
                        else:
                            _persist_browser_recovery_outcome(
                                user,
                                target_name,
                                message,
                                verified_at,
                                detail=detail,
                                server_receipt={},
                            )
                        continue

                    logger.exception("Send flow failed for %s/%s", account_name, target_name)
                    known_rejection = isinstance(exc, BrowserSendRejected)
                    if not known_rejection:
                        await _run_browser_stage("debug_send_error", save_debug_artifacts(page, account_name, target_name, "send-error"))
                    category = classify_browser_failure("send_flow", exc)
                    reason = str(exc)
                    is_login_required, login_detail = (False, '') if known_rejection else await _page_has_login_required_prompt(page)
                    if is_login_required:
                        category = "login_required"
                        reason = f"{reason}\n{login_detail}"
                        logger.warning(
                            "Account %s hit login_required during send flow: %s",
                            account_name,
                            login_detail,
                        )
                    telemetry_error = category
                    from core import unified_ledger
                    if (user.get('_unified_ticket') and category == 'friend_identity_mismatch'
                            and isinstance(exc, friend_chat_guard.FriendIdentityError)):
                        # A specific verified target failed its pane/dispatch guard.
                        # The target ledger preserves an existing unknown barrier.
                        _persist_browser_send_failure(user, target_name, '', category, reason,
                                                      datetime.now(timezone.utc).isoformat(timespec='seconds'))
                        continue
                    if (_is_stop_account_category(category) or
                            (user.get('_unified_ticket') and unified_ledger.classify_account_fault(category))):
                        cookie_export_safe = False
                        affected_targets = [
                            target_name,
                            *[target for target in targets if target not in yielded_targets],
                        ]
                        attempted_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
                        _persist_account_send_failure(
                            user,
                            category,
                            reason,
                            attempted_at,
                            affected_targets,
                        )
                        return
                    _persist_browser_send_failure(
                        user,
                        target_name,
                        message,
                        category,
                        reason,
                        datetime.now(timezone.utc).isoformat(timespec="seconds"),
                        server_receipt=send_receipt,
                        override_sent_unverified=isinstance(exc, BrowserSendRejected),
                    )
                    if streak_state.platform_refusal(send_receipt) or streak_state.platform_8101_refusal(send_receipt):
                        logger.warning("Platform refusal 8610/8101: stopping this account for the day")
                        return
                    interval = _random_delay_seconds(
                        send_strategy,
                        "messageIntervalSecondsMin",
                        "messageIntervalSecondsMax",
                    )
                    await _sleep_with_log(interval, "Delaying next browser message after failure", account_name)
                finally:
                    if im_observer_summary is not None and telemetry_summary is None:
                        # Always detach, including failures before Enter or before the normal read.
                        telemetry_summary = await _run_browser_stage(
                            'read_observer', im_observer_summary(extra_wait_seconds=0))
                        send_receipt = telemetry_summary.get("send_receipt") or {}
                        if telemetry_enter and (streak_state.platform_refusal(send_receipt) or streak_state.platform_8101_refusal(send_receipt)):
                            # Preserve the original timeout/identity exception and stop the account.
                            _persist_browser_send_failure(
                                user, target_name, "", "send_rejected", "platform risk 8610",
                                datetime.now(timezone.utc).isoformat(timespec="seconds"),
                                server_receipt=send_receipt, override_sent_unverified=True)
                    if emoji_picker_open:
                        try:
                            await _run_browser_stage('emoji_close_picker', interactive_emoji.dismiss_picker(page),
                                                     timeout_seconds=BROWSER_CLEANUP_TIMEOUT_SECONDS)
                        except (PlaywrightError, BrowserStageTimeout):
                            # Never overwrite the delivery verdict with a picker cleanup error.
                            # Preserve any active exception (including cancellation) through finally.
                            picker_cleanup_failed = True
                            logger.warning('Native emoji picker did not close; ending browser session')
                    if telemetry_key is not None:
                        try:
                            from core import recovery_queue
                            # The resolver can migrate legacy keys; observe a copy only.
                            target_ref = streak_state.resolve_target_ref(deepcopy(user), target_name)
                            queue_row = (user.get(recovery_queue.KEY) or {}).get(target_ref) or {}
                            rejection = _receipt_rejection(send_receipt) or {}
                            send_attempt_telemetry.publish(
                                logger, telemetry_key, user=user, target_ref=target_ref,
                                session_token=telemetry_session, sequence=telemetry_sequence,
                                kind=parse_chat_target(target_name)[0],
                                trigger_mode=send_attempt_telemetry.trigger(
                                    user, allow_retry, _current_run_mode(), queue_row.get("kind")),
                                route=network_mode,
                                slot=send_attempt_telemetry.template_slot(
                                    current_message_config(), message,
                                    holiday_active=send_attempt_telemetry.holiday_active(current_message_config())),
                                enter_attempted=telemetry_enter, summary=telemetry_summary,
                                receipt_strong=streak_state.receipt_is_strong(send_receipt),
                                rejected_8610=(rejection.get("key") == "status_code" and str(rejection.get("value")) == "8610"),
                                echo=telemetry_echo, error_category=telemetry_error,
                                observed_at=telemetry_time,
                                payload_kind='interactive_emoji' if emoji_label else 'text',
                                message_length=len(message) if isinstance(message, str) else None,
                                preflight=telemetry_preflight, postcheck=telemetry_postcheck,
                                response_ms=telemetry_response_ms,
                            )
                        except Exception:
                            # Monitoring must never change send or cleanup behavior.
                            pass
                    if group_guard_required:
                        await _run_browser_stage(
                            "group_disarm", saas_group_guard.disarm(page),
                            timeout_seconds=BROWSER_CLEANUP_TIMEOUT_SECONDS)
            if picker_cleanup_failed:
                return  # Do not mark unvisited targets as missing or switch chats.
        except (BrowserStageTimeout, BrowserResourceUnavailable,
                identity_security.IdentitySecurityError,
                friend_chat_guard.FriendIdentityError):
            raise
        except Exception as exc:
            for group_error in group_scan_errors:
                target_name = group_error["target"]
                if target_name in persisted_group_error_targets or target_name in yielded_targets:
                    continue
                _persist_browser_send_failure(
                    user,
                    target_name,
                    "",
                    group_error["category"],
                    group_error["reason"],
                    datetime.now(timezone.utc).isoformat(timespec="seconds"),
                )
                persisted_group_error_targets.add(target_name)
            remaining_targets = [
                target for target in targets
                if target not in yielded_targets and target not in persisted_group_error_targets
                and target not in failed_selection_targets
            ]
            attempted_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
            category = classify_browser_failure("friend_list", exc)
            reason = str(exc)
            is_login_required, login_detail = await _page_has_login_required_prompt(page)
            if is_login_required:
                category = "login_required"
                reason = f"{reason}\n{login_detail}"
            logger.exception("Target selection failed for %s", account_name)
            if _is_account_level_failure_category(category):
                _persist_account_send_failure(user, category, reason, attempted_at, remaining_targets)
            else:
                for target_name in remaining_targets:
                    _persist_browser_send_failure(user, target_name, "", category, reason, attempted_at)
            return

        for group_error in group_scan_errors:
            target_name = group_error["target"]
            if target_name in persisted_group_error_targets or target_name in yielded_targets:
                continue
            _persist_browser_send_failure(
                user,
                target_name,
                "",
                group_error["category"],
                group_error["reason"],
                datetime.now(timezone.utc).isoformat(timespec="seconds"),
            )
            persisted_group_error_targets.add(target_name)
        missing_targets = [
            target for target in targets
            if target not in yielded_targets and target not in persisted_group_error_targets
            and target not in failed_selection_targets
        ]
        if missing_targets:
            attempted_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
            for target_name in missing_targets:
                _persist_browser_send_failure(
                    user,
                    target_name,
                    "",
                    "friend_not_found",
                    "target not selected from friend list",
                    attempted_at,
                )
    except asyncio.CancelledError:
        cookie_export_safe = False
        raise
    except BrowserStageTimeout as exc:
        cookie_export_safe = False
        _record_browser_stage_failure(user, exc, targets)
    except identity_security.IdentitySecurityError as exc:
        cookie_export_safe = False
        _persist_account_send_failure(
            user,
            exc.category,
            str(exc),
            datetime.now(timezone.utc).isoformat(timespec="seconds"),
            _browser_not_started_targets(user, targets),
        )
    except friend_chat_guard.FriendIdentityError as exc:
        cookie_export_safe = False
        _persist_account_send_failure(user, exc.category, str(exc),
            datetime.now(timezone.utc).isoformat(timespec="seconds"),
            _browser_not_started_targets(user, targets))
    finally:
        if identity_gate is not None:
            try:
                logger.info(
                    "Identity security gate summary for %s: %s",
                    account_name,
                    json.dumps(identity_gate.snapshot(), ensure_ascii=True, sort_keys=True),
                )
                await identity_gate.close()
            except Exception as exc:
                logger.warning("Identity security gate cleanup failed: %s", type(exc).__name__)
        if action_gate is not None:
            try:
                action_gate.close()
                logger.info("Action report gate summary for %s: %s", account_name, json.dumps(action_gate.snapshot(), ensure_ascii=True, sort_keys=True))
            except Exception as exc:
                logger.warning("Action report gate cleanup failed: %s", type(exc).__name__)
        if session_diagnostics is not None:
            try:
                session_diagnostics.close()
                logger.info("Passive browser session diagnostics for %s: %s", account_name,
                            json.dumps(session_diagnostics.snapshot(), ensure_ascii=True, sort_keys=True))
            except Exception as exc:
                # Diagnostic publication must never bypass normal cleanup.
                logger.warning("Passive session diagnostic publication failed: %s", type(exc).__name__)
        try:
            if (cookie_session is not None and cookie_export_safe
                    and profile_config["refreshStoredCookiesAfterLogin"]):
                try:
                    await _run_browser_stage("final_cookie_snapshot", refresh_stored_cookies_from_profile(
                        context, user, account_name, cookie_session=cookie_session))
                except Exception:
                    # Keep browser state authoritative if exporting its backup fails.
                    logger.warning("Could not publish final cookie snapshot", exc_info=True)
        finally:
            try:
                if uid_collector is not None:
                    uid_collector.detach()
                    for reader in uid_collector.pending_tasks():
                        _track_browser_operation(reader)
                    await _run_browser_stage(
                        "close_uid_collector", uid_collector.aclose(),
                        timeout_seconds=BROWSER_CLEANUP_TIMEOUT_SECONDS,
                    )
            finally:
                # A cancelled export/reader must still close the browser session.
                await _cleanup_browser_session(
                    page,
                    context,
                    owned_playwright,
                    session_state,
                    browser=owned_browser,
                )


async def runTasks():
    mode = ('reconcile' if os.getenv('SPARKFLOW_RECONCILE_ONLY') == '1' else
            'scheduled_recovery' if os.getenv('SPARKFLOW_RECOVERY_PASS') == '1' else _current_run_mode())
    status = 'failed'
    counts, token = send_run_telemetry.begin_run()
    scoped_plan = all(os.getenv(name) for name in (
        'SPARKFLOW_PERSONAL_ACCOUNT_REF', 'SPARKFLOW_PERSONAL_USER_ID', 'SPARKFLOW_PERSONAL_CLAIM'))
    progress_token = _PERSONAL_BATCH_PROGRESS.set({'blocked': False, 'attempted': False} if scoped_plan else None)
    try:
        status = await _run_tasks_impl()
        return status
    except asyncio.CancelledError:
        status = 'cancelled'
        raise
    finally:
        _PERSONAL_BATCH_PROGRESS.reset(progress_token)
        send_run_telemetry.end_run(token)
        send_run_telemetry.emit(logger, 'task_finished', mode=mode, status=status, counts=counts)


async def _run_tasks_impl():
    global _ACTIVE_RUN_ID
    if send_pause.should_pause_sending():
        logger.info("Skipping task run: sending is temporarily paused")
        return "skipped_sending_paused"
    active_config = get_config(force_reload=True)
    bulk_mode = _manual_bulk_mode()
    if bulk_mode and active_config.get('protocolDryRun'):
        logger.info('Skipping manual browser batch: protocol dry-run mode is active')
        return 'skipped_sending_paused'
    from core import recovery_queue, automatic_recovery, unified_schedule
    if unified_schedule.enabled() and (not _is_manual_run() or _is_fallback_run()
                                       or os.getenv('SPARKFLOW_RECOVERY_PASS') == '1'
                                       or os.getenv('SPARKFLOW_RECONCILE_ONLY') == '1'):
        return 'skipped_unified_schedule_owns_automatic_dispatch'
    if recovery_queue.enabled(active_config) and _is_global_recovery_context() and not unified_schedule.enabled():
        return await automatic_recovery.run(
            active_config, reconcile_only=os.getenv('SPARKFLOW_RECONCILE_ONLY') == '1',
            close=os.getenv('SPARKFLOW_RECOVERY_CLOSE') == '1')
    all_user_data = get_userData(force_reload=True)
    requested_refs = _requested_account_refs()
    if requested_refs is not None:
        all_user_data = [user for user in all_user_data if user.get("account_ref") in requested_refs]
    active_user_data = [user for user in all_user_data if user.get("enabled", True)]
    disabled_user_data = [user for user in all_user_data if not user.get("enabled", True)]

    logger.info("Starting tasks with config")
    logger.info("multiTask=%s taskCount=%s", active_config["multiTask"], active_config["taskCount"])
    send_strategy = active_config.get("sendStrategy", {}) or {}
    logger.info(
        "messageConfig templateConfigured=%s variantCount=%s shuffleTargets=%s",
        bool(str(active_config.get("messageTemplate") or "").strip()),
        len(send_strategy.get("messageVariants") or []),
        bool(send_strategy.get("shuffleTargets", True)),
    )
    logger.info("hitokotoTypeCount=%s", len(active_config.get("hitokotoTypes") or []))
    logger.info("enabledUsers=%s disabledUsers=%s", len(active_user_data), len(disabled_user_data))
    for user in active_user_data:
        logger.info("user=%s targetCount=%s", user.get("username", "unknown"), len(user["targets"]))
    for user in disabled_user_data:
        logger.info("skipping disabled user=%s", user.get("username", "unknown"))

    run_id = uuid.uuid4().hex
    started_at = datetime.now(timezone.utc)
    _ACTIVE_RUN_ID = run_id
    run_status = "completed"

    try:
        if not active_user_data:
            run_status = "skipped_no_enabled_accounts"
            logger.warning("No enabled accounts are available for the task run")
            return run_status

        groups = personal_streak.account_groups(
            active_config, active_user_data, manual=_is_manual_run() and not _is_fallback_run(),
            profile_key=os.getenv("SPARKFLOW_PERSONAL_USER_ID", ""),
            revision=os.getenv("SPARKFLOW_PERSONAL_REVISION", ""),
            claim=os.getenv("SPARKFLOW_PERSONAL_CLAIM", ""),
            profile_account_ref=os.getenv('SPARKFLOW_PERSONAL_ACCOUNT_REF', ''),
        )
        runnable_groups = [(config, _prepare_active_users_for_run(config, accounts)) for config, accounts in groups]
        runnable_user_data = [user for _, accounts in runnable_groups for user in accounts]
        if not runnable_user_data:
            run_status = _personal_batch_status() or 'skipped_no_runnable_accounts'
            return run_status

        for user in runnable_user_data:
            streak_state.reconcile_account(user, started_at)

        with task_run_lock():
            protocol_used = False
            for group_config, group_accounts in runnable_groups:
                protocol_user_data, browser_user_data = ([], group_accounts) if bulk_mode else _split_sender_modes(group_config, group_accounts)
                protocol_used = protocol_used or bool(protocol_user_data)
                if protocol_user_data:
                    # The protocol child may have dispatched even if it raises;
                    # do not let a later browser block reopen the whole batch.
                    _note_personal_batch(attempted=True)
                    try:
                        await run_protocol_tasks(group_config, protocol_user_data, build_message, run_id=run_id)
                    except Exception as exc:
                        logger.error("Protocol sender run failed before fallback selection: %s", exc)
                    fallback_users = _prepare_protocol_fallback_users(group_config, protocol_user_data)
                    if fallback_users:
                        await run_browser_tasks(group_config, fallback_users, fallback=True)
                if bulk_mode:
                    with streak_state.using_schedule_timezone(_schedule_timezone(group_config)):
                        await run_browser_tasks(group_config, browser_user_data)
                else:
                    await run_browser_tasks(group_config, browser_user_data)
            if (os.getenv('SPARKFLOW_PERSONAL_ACCOUNT_REF') and len(runnable_user_data) == 1
                    and not protocol_used and send_run_telemetry.observed('account_deferred') == 1
                    and not (_PERSONAL_BATCH_PROGRESS.get() or {}).get('attempted')
                    and _personal_batch_status() is None):
                # Admission contention happened before any request. Keep this
                # account's batch due, using the same retry path as a busy lock.
                run_status = 'skipped_task_in_progress'
            else:
                run_status = _personal_batch_status() or run_status
    except TaskRunAlreadyInProgress:
        run_status = "skipped_task_in_progress"
        logger.warning("Skipping task run because another task run is already in progress")
    except Exception:
        run_status = "failed"
        raise
    finally:
        try:
            finished_users = get_userData(force_reload=True)
            _append_streak_run_report(
                run_id,
                started_at,
                active_config,
                finished_users,
                run_status=run_status,
            )
            try:
                notifications.notify_run_finished(
                    run_id,
                    run_status,
                    active_config,
                    finished_users,
                    schedule_tz=_schedule_timezone(),
                    send_window=_normalize_send_window(active_config),
                    manual_run=_is_manual_run(),
                    fallback_run=_is_fallback_run(),
                    **({'legacy_summary': False} if personal_streak.unified_schedule_enabled() else {}),
                )
            except Exception as exc:
                logger.warning("run notification hook failed: %s", type(exc).__name__)
        finally:
            _ACTIVE_RUN_ID = ""
    return run_status


class TaskRunAlreadyInProgress(RuntimeError):
    """Raised when a live task process already owns the global run lock."""


@contextmanager
def task_run_lock(path=None):
    lock_path = Path(path) if path is not None else Path("logs/task.run.lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    guard = FileLock(f"{lock_path}.guard", timeout=0)
    try:
        guard.acquire()
    except FileLockTimeout as exc:
        raise TaskRunAlreadyInProgress(
            "another task run is already in progress"
        ) from exc

    token = uuid.uuid4().hex
    temp_path = lock_path.with_name(f".{lock_path.name}.{token}.tmp")
    metadata = json.dumps(
        {
            "pid": os.getpid(),
            "token": token,
            "createdAt": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        },
        ensure_ascii=False,
    )
    try:
        temp_path.write_text(metadata + "\n", encoding="utf-8")
        os.replace(temp_path, lock_path)
        yield
    finally:
        try:
            current = json.loads(lock_path.read_text(encoding="utf-8"))
        except (FileNotFoundError, json.JSONDecodeError, OSError):
            current = {}
        if str(current.get("token") or "") == token:
            try:
                lock_path.unlink()
            except FileNotFoundError:
                pass
        try:
            temp_path.unlink()
        except FileNotFoundError:
            pass
        guard.release()
