import asyncio
import logging
from urllib.parse import urlsplit

from core.browser import (
    account_profile_name,
    acquire_browser_account_lock,
    douyin_network_modes,
    first_scrollable_element,
    get_browser,
    get_persistent_browser_context,
    normalize_persistent_profile_config,
    release_browser_account_lock,
)
from core import im_ui
from core import session_check
from core.friend_identity import UserDetailCollector, combine_scan_entries, uid_collection_enabled
from core.identity import (
    CATEGORY_IDENTITY_CONFLICT,
    CATEGORY_IDENTITY_UNVERIFIED,
    IdentityUnavailable,
    account_uid,
    fetch_trusted_identity,
)
from core.login import CARD_NOT_READY_MESSAGE, collect_login_result
from core.streak_state import AUTH_COOKIE_NAMES
from utils.config import get_config, normalize_unique_id
from utils.logger import setup_logger


# The refresh runs inside the web process; without this the route/count/complete
# lines never reach logs/app.log and a failed refresh is invisible.
logger = setup_logger(level=logging.DEBUG)


CATEGORY_LOGIN_REQUIRED = "login_required"
CATEGORY_NETWORK_UNAVAILABLE = "network_unavailable"
CATEGORY_STRUCTURE_CHANGED = "structure_changed"
CATEGORY_EMPTY_RESULT = "empty_result"
CATEGORY_INCOMPLETE_SCAN = "incomplete_scan"
CATEGORY_BROWSER_CLEANUP_BLOCKED = "browser_cleanup_blocked"

CATEGORY_LABELS = {
    CATEGORY_LOGIN_REQUIRED: "登录失效",
    CATEGORY_IDENTITY_CONFLICT: "账号身份冲突",
    "browser_page_unavailable": "身份暂时无法核实",
    CATEGORY_NETWORK_UNAVAILABLE: "网络不可用",
    CATEGORY_STRUCTURE_CHANGED: "页面结构变化",
    CATEGORY_EMPTY_RESULT: "未读到好友",
    CATEGORY_INCOMPLETE_SCAN: "读取不完整",
}


class FriendScanResult(list):
    """Friend names plus whether the scan provably reached the end of the list.

    Behaves exactly like a list so existing callers keep working, but carries
    ``complete`` so the caller can decide whether the result is strong enough to
    refresh the send-time friend index. ``reason`` explains why an incomplete
    scan stopped so the console can show it. When completeness is unknown (for
    example a test double returning a plain list) it stays ``False``.
    """

    complete = False
    reason = ""
    uid_entries = ()
    uid_summary = None

    def __init__(self, names=(), *, complete=False, reason="", uid_entries=(), uid_summary=None):
        super().__init__(names)
        self.complete = bool(complete)
        self.reason = str(reason or "")
        # Passive profile responses and proven one-to-one list rows.
        # They only add stable keys; names and completeness stay DOM-owned.
        self.uid_entries = [dict(entry) for entry in uid_entries or ()]
        self.uid_summary = dict(uid_summary or {})

    def finish_identities(self, collector, account):
        self.uid_summary = collector.summary()
        rows = self.uid_entries if self.complete and not self.uid_summary.get("disabled") else []
        self.uid_entries = combine_scan_entries(collector.entries(), rows, account)
        self.uid_summary.update(rowCount=len(rows), uidCount=len(self.uid_entries))


class FriendRefreshError(RuntimeError):
    """Friend refresh failure carrying a user-actionable category."""

    def __init__(self, message, *, category=CATEGORY_STRUCTURE_CHANGED):
        super().__init__(message)
        self.category = category


CREATOR_HOME_URL = "https://creator.douyin.com/"
# The creator centre identity card is client-rendered and measured at 25-30s on a
# cold cookie-only context, so this budget must cover a slow render instead of
# turning it into a login failure.
LOGIN_IDENTITY_TIMEOUT_MS = 60000
IDENTITY_READ_ATTEMPTS = 2
# A retry is only worth it when the first attempt failed inside this window (a
# transient blank render); a failure that needed the whole budget is not that case.
IDENTITY_RETRY_FAST_FAIL_MS = 15000
# The retry starts from a freshly reloaded page, which needs the same cold render
# time as the first attempt, so it gets a little more than the fast-failure window.
IDENTITY_RETRY_BUDGET_MS = 20000
# The reload before the retry only has to bring the shell back so the card can
# render; waiting a full navigation timeout there would stall the save.
IDENTITY_RELOAD_TIMEOUT_SECONDS = 20
CHAT_PAGE_URL = "https://creator.douyin.com/creator-micro/data/following/chat"
FRIENDS_TAB_SELECTOR = 'xpath=//*[@id="sub-app"]/div/div/div[1]/div[2]'
# Douyin's chat page is a virtualized list and its generated wrapper classes and
# child indexes change frequently.  Keep semantic/current selectors first, with
# the historical XPath selectors last for older page variants.
FRIEND_ROW_SELECTORS = (
    '#sub-app li[role="listitem"]:has([class*="item-header-name-"])',
    '#sub-app li.semi-list-item:has([class*="item-header-name-"])',
    'xpath=//*[@id="sub-app"]//div[contains(@class, "semi-list-item-body") and .//*[contains(@class, "item-header-name-")]]',
    'xpath=//*[@id="sub-app"]/div/div[1]/div[2]/div[2]//div[contains(@class, "semi-list-item-body semi-list-item-body-flex-start")]',
)
SCROLLABLE_FRIENDS_SELECTORS = (
    '#sub-app [role="grid"]',
    '#sub-app .ReactVirtualized__Grid',
    '#sub-app [class*="semi-list"] ul',
    '#sub-app ul > div',
    'xpath=//*[@id="sub-app"]/div/div[1]/div[2]/div[2]/div/div/div[3]/div/div/div/ul/div',
)
NO_MORE_SELECTORS = (
    'xpath=//div[contains(@class, "no-more-tip-ftdJnu")]',
    'xpath=//*[@id="sub-app"]//*[contains(normalize-space(.), "没有更多")]',
    'xpath=//*[@id="sub-app"]//*[contains(normalize-space(.), "暂无")]',
)
LOADING_SELECTORS = (
    'xpath=//div[contains(@class, "semi-spin")]',
    '#sub-app [class*="loading"]',
    '#sub-app [class*="Loading"]',
)
FRIEND_NAME_SELECTORS = (
    'xpath=.//*[contains(@class, "item-header-name-")]',
    '[class*="item-header-name-"]',
)
# New IM SaaS chat page: verified in the public bundle
# (__federation_expose_default_export.aab99327.js). Rows are divs marked
# data-e2e="conversation-item"; the title node is
# .conversationConversationItemtitle; the virtual list scrolls inside
# .conversationConversationListwrapper.
SAAS_FRIEND_ROW_SELECTOR = im_ui.SAAS_ROW_SELECTOR
SAAS_FRIEND_NAME_SELECTOR = im_ui.SAAS_NAME_SELECTOR
SAAS_FRIEND_SCROLL_SELECTORS = im_ui.SAAS_SCROLL_SELECTORS

# Backward-compatible aliases for callers/tests that imported the old constants.
TARGET_SELECTOR = FRIEND_ROW_SELECTORS[-1]
SCROLLABLE_FRIENDS_SELECTOR = SCROLLABLE_FRIENDS_SELECTORS[-1]
NO_MORE_SELECTOR = NO_MORE_SELECTORS[0]
LOADING_SELECTOR = LOADING_SELECTORS[0]
FIRST_FRIEND_SELECTOR = FRIEND_ROW_SELECTORS[0]
FRIEND_NAME_SELECTOR = FRIEND_NAME_SELECTORS[0]
LOGIN_MASK_SELECTORS = [".login-mask", ".login-guide-container", ".login-img-code-wrapper"]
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
FRIEND_LIST_EMPTY_ROUNDS = 6
FRIEND_LIST_EMPTY_WAIT_SECONDS = 1.5
FRIEND_LIST_READY_TIMEOUT_SECONDS = 150
# A page that proves the session is dead renders an error shell and never
# mounts #sub-app, so waiting out the whole readiness timeout only delays the
# verdict and burns the patrol budget. Probe the login prompt this often while
# waiting, not on every 0.5s tick (the probe reads the page body).
LOGIN_PROBE_INTERVAL_SECONDS = 5
# A virtualized list can stop producing rows long before it is exhausted, so
# these bounds only end the read; they never prove the list was fully read.
FRIEND_LIST_IDLE_ROUNDS = 5
FRIEND_LIST_STUCK_ROUNDS = 2
# Budget for the SaaS micro-frontend to mount after #sub-app appears. The
# legacy probe short-circuits this on pages that are already legacy.
SAAS_UI_DETECT_TIMEOUT_MS = 20000
SCROLL_STEP_PX = 800
SCROLL_SETTLE_SECONDS = 1.5
SAAS_FRIEND_QUIET_SECONDS = 8
SAAS_FRIEND_SCAN_BUDGET_SECONDS = 120
# How long to wait for in-flight user_detail response bodies after the read.
UID_DRAIN_TIMEOUT_SECONDS = 5


def browser_account_cleanup_blocked(account):
    """Whether a prior browser reader still owns this account's profile lock."""
    # tasks owns the fail-closed registry.  This lazy import avoids importing the
    # sender while module initialization is still resolving its browser helpers.
    from core import tasks

    return bool(account.get("browser_cleanup_blocked")) or (
        account_profile_name(account) in tasks._BLOCKED_BROWSER_LOCKS
    )


def retain_browser_account_lock_for_cleanup(account, lock_handle, lock_path, lock_token, account_name):
    """Fail closed when a passive response reader did not acknowledge exit."""
    from datetime import datetime, timezone

    from core import tasks

    lock_key = account_profile_name(account)
    tasks._BLOCKED_BROWSER_LOCKS[lock_key] = (lock_handle, lock_path, lock_token)
    tasks._persist_account_send_failure(
        account,
        CATEGORY_BROWSER_CLEANUP_BLOCKED,
        "browser cleanup not proven complete",
        datetime.now(timezone.utc).isoformat(timespec="seconds"),
        list(account.get("targets") or []),
    )


async def close_uid_collectors(*collectors):
    """Detach and bound-close collectors without losing cancellation cleanup.

    ``False`` means a reader remains alive and its account lock must stay held.
    Callers still close every browser handle and re-raise cancellation afterward.
    """
    complete = True
    cancelled = False
    for collector in collectors:
        if collector is None:
            continue
        try:
            from core import tasks
            for reader in collector.pending_tasks():
                tasks._track_browser_operation(reader)
            closed = await collector.aclose()
            if not closed:
                complete = False
        except asyncio.CancelledError:
            cancelled = True
            complete = False
        except Exception:
            logger.debug("Failed to close uid collector", exc_info=True)
            complete = False
        try:
            if collector.pending_tasks():
                complete = False
        except Exception:
            complete = False
    return complete, cancelled


async def _close_friend_refresh_resources(page, context, browser, playwright):
    """Return (complete, cancelled) after attempting every owned close."""
    complete = True
    cancelled = False
    for resource, method, label in (
        (page, "close", "page"),
        (context, "close", "context"),
        (browser, "close", "browser"),
        (playwright, "stop", "Playwright"),
    ):
        if resource is None:
            continue
        try:
            await getattr(resource, method)()
        except asyncio.CancelledError:
            complete = False
            cancelled = True
        except Exception:
            complete = False
            logger.debug("Failed to close friend refresh %s", label, exc_info=True)
    return complete, cancelled


def update_collection_progress(new_names_count, no_more_visible, scroll_moved, idle_rounds, stuck_rounds, idle_limit=5, stuck_limit=2):
    next_idle_rounds = 0 if new_names_count > 0 else idle_rounds + 1
    next_stuck_rounds = 0 if scroll_moved else stuck_rounds + 1
    should_stop = no_more_visible or next_idle_rounds >= idle_limit or next_stuck_rounds >= stuck_limit
    return should_stop, next_idle_rounds, next_stuck_rounds


async def _ensure_logged_in(page):
    for selector in LOGIN_MASK_SELECTORS:
        try:
            locator = page.locator(selector).first
            if await locator.count() > 0 and await locator.is_visible():
                raise FriendRefreshError(
                    "账号登录已失效，请重新扫码登录",
                    category=CATEGORY_LOGIN_REQUIRED,
                )
        except FriendRefreshError:
            raise
        except Exception:
            continue


async def _dismiss_non_login_dialogs(page):
    # Share the sender's scoped, fail-closed policy. Never click page-wide text
    # that could be a chat message rather than an actual dialog control.
    from core.tasks import BrowserDialogBlocked, _dismiss_non_login_dialogs as inspect_dialogs
    try:
        return bool(await inspect_dialogs(page, "friend-refresh", "friend_list"))
    except BrowserDialogBlocked as exc:
        raise FriendRefreshError(str(exc), category=exc.category) from exc


async def _click_friends_tab(page):
    await page.wait_for_selector("#sub-app", timeout=FRIEND_LIST_READY_TIMEOUT_SECONDS * 1000)
    try:
        await page.get_by_role("tab", name="朋友私信", exact=True).click(timeout=5000)
        return
    except Exception:
        pass

    try:
        await page.locator(FRIENDS_TAB_SELECTOR).click(timeout=10000)
        return
    except Exception:
        pass

    try:
        await page.get_by_text("朋友私信", exact=True).click(timeout=10000)
        return
    except Exception as exc:
        raise RuntimeError("未找到朋友私信标签") from exc


async def _friend_list_dom_summary(page):
    return await page.evaluate(
        """() => {
            const sub = document.querySelector('#sub-app');
            if (!sub) {
                return { hasSubApp: false, ulCount: 0, liCount: 0, listItemCount: 0, nameSpanCount: 0, text: '' };
            }
            return {
                hasSubApp: true,
                ulCount: sub.querySelectorAll('ul').length,
                liCount: sub.querySelectorAll('li').length,
                listItemCount: sub.querySelectorAll('[class*="list-item"]').length,
                nameSpanCount: sub.querySelectorAll('[class*="item-header-name"]').length,
                text: (sub.innerText || '').split(String.fromCharCode(10)).join(' ').slice(0, 500),
            };
        }"""
    )


async def _first_visible_locator(page, selectors):
    for selector in selectors:
        try:
            # Cached inactive lists may precede the visible tab in DOM order.
            # Keep readiness and downstream scans scoped to visible rows.
            locator = page.locator(selector).filter(visible=True)
            count = await locator.count()
            for index in range(min(count, 5)):
                item = locator.nth(index)
                if await item.is_visible(timeout=500):
                    return selector, locator
        except Exception:
            continue
    return "", None


async def _wait_for_friend_rows_or_empty(page, timeout_seconds=FRIEND_LIST_READY_TIMEOUT_SECONDS):
    started_at = asyncio.get_running_loop().time()
    while asyncio.get_running_loop().time() - started_at < timeout_seconds:
        await _dismiss_non_login_dialogs(page)
        selector, locator = await _first_visible_locator(page, FRIEND_ROW_SELECTORS)
        if locator:
            logger.debug("Friend list ready via selector %s", selector)
            return selector, locator

        # The SaaS conversation list renders data-e2e rows instead of the
        # legacy list-item markup; its presence is equally valid readiness.
        saas_locator = page.locator(SAAS_FRIEND_ROW_SELECTOR).filter(visible=True)
        if await saas_locator.count() > 0:
            try:
                if await saas_locator.first.is_visible(timeout=500):
                    return SAAS_FRIEND_ROW_SELECTOR, saas_locator
            except Exception:
                pass

        summary = await _friend_list_dom_summary(page)
        if int(summary.get("nameSpanCount") or 0) > 0:
            selector, locator = await _first_visible_locator(page, FRIEND_ROW_SELECTORS)
            if locator:
                return selector, locator

        loading_selector, _ = await _first_visible_locator(page, LOADING_SELECTORS)
        if loading_selector:
            await asyncio.sleep(FRIEND_LIST_EMPTY_WAIT_SECONDS)
            continue

        # A genuinely empty friend list is valid; do not turn it into a timeout.
        text = str(summary.get("text") or "")
        if any(marker in text for marker in ("暂无", "没有更多")):
            return "", None
        await asyncio.sleep(0.5)

    summary = await _friend_list_dom_summary(page)
    # The chat page loaded but never exposed friend rows: a page/selector change,
    # not a transport failure.
    raise FriendRefreshError(
        "friend list did not become ready within timeout; "
        f"dom={summary}",
        category=CATEGORY_STRUCTURE_CHANGED,
    )


async def _wait_for_chat_or_login(page, timeout_seconds=FRIEND_LIST_READY_TIMEOUT_SECONDS):
    if not timeout_seconds:
        timeout_seconds = FRIEND_LIST_READY_TIMEOUT_SECONDS
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_seconds
    next_login_probe = loop.time() + LOGIN_PROBE_INTERVAL_SECONDS
    while loop.time() < deadline:
        await _ensure_logged_in(page)
        try:
            if await page.locator("#sub-app").count() > 0:
                return
        except Exception:
            pass
        if loop.time() >= next_login_probe:
            next_login_probe = loop.time() + LOGIN_PROBE_INTERVAL_SECONDS
            # Fail fast when the page itself says the session is unusable: the
            # error shell ("页面暂时无法打开 … 请重新登录") renders no chat UI, so
            # only this probe can tell a dead login from a slow render.
            from core.tasks import _page_has_login_required_prompt

            required, detail = await _page_has_login_required_prompt(page)
            if required:
                raise FriendRefreshError(
                    f"私信页显示登录已失效：{detail}",
                    category=CATEGORY_LOGIN_REQUIRED,
                )
        await asyncio.sleep(0.5)
    raise FriendRefreshError(
        "chat page did not load within timeout",
        category=CATEGORY_STRUCTURE_CHANGED,
    )


async def _read_friend_name(element):
    for selector in FRIEND_NAME_SELECTORS:
        try:
            locator = element.locator(selector).first
            if await locator.count() == 0:
                continue
            raw_text = await locator.inner_text(timeout=1000)
            name = raw_text.strip() or raw_text.replace("\r", " ").replace("\n", " ")
        except Exception:
            continue
        if name:
            return name
    return ""


async def _legacy_friend_entry(element, name):
    from core.friend_chat_guard import _COMMON
    # Match the sender's legacy row and reread the title synchronously with
    # its identity. A recycled row can never inherit a prior row's name.
    script = "(row, name)=>{" + _COMMON + r"""
    if (!legacyRows().includes(row) || nameOf(row) !== name || !committedFiber(row).committed) return null;
    const ids = read(row), uid = ids.peer[0], secUid = ids.sec[0];
    if (!consistent(ids) || !secUid || !/^[1-9]\d{0,24}$/.test(uid || '') ||
        (!ids.conversation.length && !ids.thread.length)) return null;
    if (ids.thread.length && ids.thread[0].split(':').slice(2).filter(id => id === uid).length !== 1) return null;
    return {uid, secUid, nickname:name};
    }"""
    try:
        entry = await element.evaluate(script, name)
    except Exception:
        return None
    return entry if isinstance(entry, dict) and entry.get("nickname") == name else None


async def _legacy_friend_ui_present(page):
    """True once the legacy friend list UI is confirmed on the page."""
    # Small offline page doubles used by the unit suite expose only the legacy
    # shell marker. Real Playwright pages have ``get_by_role`` and continue
    # through the stricter row/tab probes below.
    if not hasattr(page, "get_by_role"):
        try:
            return await page.locator("#sub-app").count() > 0
        except Exception:
            return False
    try:
        _, rows = await _first_visible_locator(page, FRIEND_ROW_SELECTORS)
        if rows is not None:
            return True
        for name in ("朋友私信", "群消息"):
            if await page.get_by_role("tab", name=name, exact=True).count() > 0:
                return True
    except Exception:
        pass
    return False


async def collect_friend_names(page, on_progress=None):
    await _wait_for_chat_or_login(page)
    # The SaaS micro-frontend mounts asynchronously after #sub-app exists; a
    # single instant probe can miss it and strand the refresh on legacy
    # selectors that can never match. Wait for either variant, whichever the
    # page proves first.
    if await im_ui.wait_for_saas_ui(
        page,
        timeout_ms=SAAS_UI_DETECT_TIMEOUT_MS,
        legacy_probe=lambda: _legacy_friend_ui_present(page),
    ):
        result = await _collect_saas_friend_names(page, on_progress=on_progress)
        if result is not None:
            return result
    await _click_friends_tab(page)
    _, target_locator = await _wait_for_friend_rows_or_empty(page)
    if not target_locator:
        # The page announced the end of the list before rendering any row: a
        # genuinely empty friend list, which is a complete read.
        return FriendScanResult(complete=True)

    found_names = []
    seen_names = set()
    idle_rounds = 0
    stuck_rounds = 0
    collect_ids = uid_collection_enabled("refresh")
    row_entries = {}

    while True:
        _, target_locator = await _first_visible_locator(page, FRIEND_ROW_SELECTORS)
        if not target_locator:
            if found_names:
                return FriendScanResult(found_names, reason="读取过程中好友行消失")
            raise RuntimeError("好友列表已加载但未找到可读取的好友行")

        target_elements = await target_locator.all()
        new_names_count = 0
        for element in target_elements:
            name = await _read_friend_name(element)
            if name and collect_ids:
                peer = await _legacy_friend_entry(element, name)
                if peer:
                    row_entries[(name, peer["uid"], peer["secUid"])] = peer
            if not name or name in seen_names:
                continue
            seen_names.add(name)
            found_names.append(name)
            new_names_count += 1

        if on_progress is not None:
            on_progress(len(found_names))

        no_more_selector, _ = await _first_visible_locator(page, NO_MORE_SELECTORS)
        if no_more_selector:
            return FriendScanResult(found_names, complete=True, uid_entries=row_entries.values())

        loading_selector, _ = await _first_visible_locator(page, LOADING_SELECTORS)
        if loading_selector:
            await asyncio.sleep(SCROLL_SETTLE_SECONDS)

        scrollable_selector, scrollable_element = await first_scrollable_element(
            page, SCROLLABLE_FRIENDS_SELECTORS
        )
        if not scrollable_element:
            if found_names:
                return FriendScanResult(found_names, reason="未找到好友列表滚动容器")
            raise RuntimeError("未找到好友列表滚动容器")

        metrics = await page.evaluate(
            """(element) => ({
                clientHeight: element.clientHeight,
                scrollHeight: element.scrollHeight,
            })""",
            scrollable_element,
        )
        if int(metrics.get("scrollHeight") or 0) <= int(metrics.get("clientHeight") or 0):
            # The container has nothing below the viewport, so the virtual list
            # has already rendered every row: the read provably reached the end.
            return FriendScanResult(found_names, complete=True, uid_entries=row_entries.values())

        before_top = await page.evaluate("(element) => element.scrollTop", scrollable_element)
        await page.evaluate(
            f"(element) => element.scrollTop += {SCROLL_STEP_PX}",
            scrollable_element,
        )
        await asyncio.sleep(SCROLL_SETTLE_SECONDS)
        after_top = await page.evaluate("(element) => element.scrollTop", scrollable_element)
        logger.debug(
            "Friend list refresh scroll selector=%s before=%s after=%s names=%s",
            scrollable_selector,
            before_top,
            after_top,
            len(found_names),
        )

        should_stop, idle_rounds, stuck_rounds = update_collection_progress(
            new_names_count=new_names_count,
            no_more_visible=False,
            scroll_moved=after_top > before_top,
            idle_rounds=idle_rounds,
            stuck_rounds=stuck_rounds,
            idle_limit=FRIEND_LIST_IDLE_ROUNDS,
            stuck_limit=FRIEND_LIST_STUCK_ROUNDS,
        )
        if should_stop:
            reason = (
                "列表滚动没有继续推进"
                if stuck_rounds >= FRIEND_LIST_STUCK_ROUNDS
                else "连续多轮没有读到新的好友"
            )
            return FriendScanResult(found_names, reason=reason)


async def _read_saas_friend_row(element):
    """Return ``(name, conversation_type, optional_identity)`` for one SaaS conversation row.

    ``conversation_type`` comes from the row's React fiber
    (``memoizedProps.conversation.type``): the 消息/全部 filter lists every
    conversation kind, so only ``1`` (ONE_TO_ONE_CHAT, verified in the public
    bundle's ``ConversationType`` enum) may be cached as a friend. ``None``
    means the row's type could not be proven — the caller must treat the scan
    as incomplete rather than risk caching a group as a friend.
    """
    from core import saas_group_guard
    snapshot = await saas_group_guard.read_row_metadata(element)
    if not snapshot:
        return "", None, None
    return snapshot["name"], snapshot["type"], snapshot.get("uid") and snapshot


async def _collect_saas_friend_names(page, on_progress=None):
    """Read the new IM SaaS conversation list without clicking any row.

    The SaaS page has no 朋友私信/群消息 role tabs; it filters through the
    分组 tag bar instead. ``friend`` maps to the 消息/全部 tag, which also
    lists group conversations, so every row is classified by its fiber
    conversation type before its title may enter the friend cache.
    """
    if not await im_ui.is_saas_ui(page):
        return None
    activated = await im_ui.activate_saas_filter(page, "friend")
    if not activated:
        # SaaS shell present but the filter could not be confirmed: fail
        # loudly rather than risk reading stranger/group rows as friends.
        raise FriendRefreshError(
            "新版 IM 页面已出现但好友筛选状态无法确认",
            category=CATEGORY_STRUCTURE_CHANGED,
        )
    await _wait_for_saas_rows_or_empty(page)

    found_names = []
    seen_names = set()
    loop = asyncio.get_running_loop()
    deadline = loop.time() + SAAS_FRIEND_SCAN_BUDGET_SECONDS
    quiet_since = None
    unresolved_since = None
    previous_snapshot = None
    stuck_rounds = 0
    started_list = False
    collect_ids = uid_collection_enabled("refresh")
    row_entries = {}

    while loop.time() < deadline:
        _, container = await first_scrollable_element(page, SAAS_FRIEND_SCROLL_SELECTORS)
        if container and not started_list:
            started_list = True
            if await container.evaluate("(el) => el.scrollTop > 0"):
                await container.evaluate("(el) => { el.scrollTop = 0; }")
                await asyncio.sleep(SCROLL_SETTLE_SECONDS)
        # ElementHandle selectors are scoped to the scroll container already;
        # the page-level #sub-app ancestor is outside that search root.
        rows = await container.query_selector_all(':scope [data-e2e="conversation-item"]') if container else []
        visible_rows = [row for row in rows if await row.is_visible()]
        if not visible_rows:
            empty = page.locator(".LeftPanelEmptywrapper").filter(visible=True)
            if not seen_names and await empty.count():
                if quiet_since is not None and previous_snapshot == "empty" and loop.time() - quiet_since >= SAAS_FRIEND_QUIET_SECONDS:
                    if await im_ui.saas_filter_is_active(page, "friend"):
                        return FriendScanResult(complete=True)
                    break
                if previous_snapshot != "empty":
                    quiet_since = loop.time()
                previous_snapshot = "empty"
                await asyncio.sleep(SCROLL_SETTLE_SECONDS)
                continue
            return FriendScanResult(found_names, reason="未找到可读取的好友列表")

        row_snapshot = []
        unresolved = False
        for element in visible_rows:
            name, conversation_type, peer = await _read_saas_friend_row(element)
            pair = (peer["uid"], peer["secUid"]) if collect_ids and peer else None
            row_snapshot.append((conversation_type, name, pair))
            if pair and conversation_type == 1 and name:
                row_entries[(name, pair)] = dict(nickname=name, uid=pair[0], secUid=pair[1])
            if conversation_type is None or (conversation_type == 1 and not name):
                unresolved = True
            if conversation_type == 1 and name and name not in seen_names:
                seen_names.add(name)
                found_names.append(name)
        if on_progress is not None:
            on_progress(len(found_names))

        # Re-read the same slice before scrolling past a row whose type or
        # title is still hydrating. Never silently omit it from a finished scan.
        if unresolved:
            quiet_since = None
            unresolved_since = unresolved_since if unresolved_since is not None else loop.time()
            if loop.time() - unresolved_since >= SAAS_FRIEND_QUIET_SECONDS:
                return FriendScanResult(found_names, reason="新版列表存在尚未读到类型或昵称的会话行")
            await asyncio.sleep(SCROLL_SETTLE_SECONDS)
            continue
        unresolved_since = None

        metrics = await page.evaluate(
            """(el) => ({top: el.scrollTop, viewport: el.clientHeight, height: el.scrollHeight})""",
            container,
        )
        top, viewport, height = (metrics[k] for k in ("top", "viewport", "height"))
        if viewport <= 0:
            return FriendScanResult(found_names, reason="好友列表滚动容器已隐藏")
        if top + viewport >= height - 1:
            # The current page may grow after hitting its bottom. Require both
            # row contents and geometry to settle for an elapsed quiet period.
            # This is coverage of the loaded conversation list, not proof of
            # every friend on the platform.
            snapshot = (top, viewport, height, row_snapshot)
            if quiet_since is None or snapshot != previous_snapshot:
                quiet_since = loop.time()
                previous_snapshot = snapshot
            elif loop.time() - quiet_since >= SAAS_FRIEND_QUIET_SECONDS:
                if await im_ui.saas_filter_is_active(page, "friend"):
                    return FriendScanResult(found_names, complete=True, uid_entries=row_entries.values())
                break
            stuck_rounds = 0
        else:
            quiet_since = None
            # A fixed 800px jump can skip rows of a short virtualized viewport.
            delta = max(1, min(SCROLL_STEP_PX, int(viewport * 0.75)))
            await container.evaluate("(el, delta) => { el.scrollTop += delta; }", delta)
            await asyncio.sleep(SCROLL_SETTLE_SECONDS)
            new_top = await container.evaluate("(el) => el.scrollTop")
            stuck_rounds = stuck_rounds + 1 if new_top <= top else 0
            if stuck_rounds >= FRIEND_LIST_STUCK_ROUNDS:
                return FriendScanResult(found_names, reason="列表未到末尾但滚动没有继续推进")
            continue
        await asyncio.sleep(SCROLL_SETTLE_SECONDS)

    return FriendScanResult(found_names, reason="好友列表在读取时限内未稳定，或好友筛选状态已变化")


async def _read_saas_friend_name(element):
    try:
        locator = element.locator(SAAS_FRIEND_NAME_SELECTOR).first
        if await locator.count() == 0:
            return ""
        raw_text = await locator.inner_text(timeout=1000)
        return raw_text.strip() or raw_text.replace("\r", " ").replace("\n", " ")
    except Exception:
        return ""


async def _wait_for_saas_rows_or_empty(page, timeout_seconds=FRIEND_LIST_READY_TIMEOUT_SECONDS):
    started_at = asyncio.get_running_loop().time()
    while asyncio.get_running_loop().time() - started_at < timeout_seconds:
        rows = page.locator(SAAS_FRIEND_ROW_SELECTOR).filter(visible=True)
        if await rows.count():
            return
        # Empty-state markers verified in the bundle: LeftPanelEmptywrapper
        # renders 暂无会话 / 暂无相关陌生人消息.
        try:
            empty = page.locator(".LeftPanelEmptywrapper")
            if await empty.count() > 0 and await empty.first.is_visible():
                return
        except Exception:
            pass
        await asyncio.sleep(0.5)
    raise FriendRefreshError(
        "saas friend list did not become ready within timeout",
        category=CATEGORY_STRUCTURE_CHANGED,
    )


def _is_creator_page(url, *, chat=False):
    try:
        parts = urlsplit(url)
        return (
            parts.scheme == "https" and parts.hostname == "creator.douyin.com"
            and parts.port in {None, 443} and not parts.username and not parts.password
            and (not chat or parts.path.rstrip("/") == urlsplit(CHAT_PAGE_URL).path)
        )
    except (TypeError, ValueError):
        return False


async def _verify_bound_chat_list(page):
    """Prove the current list is readable after checking the browser UID."""
    await _ensure_logged_in(page)
    saas = await im_ui.wait_for_saas_ui(
        page, timeout_ms=SAAS_UI_DETECT_TIMEOUT_MS,
        legacy_probe=lambda: _legacy_friend_ui_present(page),
    )
    if saas:
        try:
            if not await im_ui.activate_saas_filter(page, "friend"):
                raise FriendRefreshError("无法确认新版私信页的会话筛选状态。")
        except im_ui.SaasFilterError as exc:
            raise FriendRefreshError("新版私信页的会话筛选暂不可用。") from exc
        await _wait_for_saas_rows_or_empty(page)
        if not await im_ui.saas_filter_is_active(page, "friend"):
            raise FriendRefreshError("验证期间会话筛选状态已变化。")
    elif await _legacy_friend_ui_present(page):
        await _click_friends_tab(page)
        await _wait_for_friend_rows_or_empty(page)
    else:
        await _ensure_logged_in(page)
        raise FriendRefreshError("未识别到可用的私信列表。")
    await _ensure_logged_in(page)


async def _verify_import_on_chat(page, context):
    """Read the chat list and identify the isolated browser without opening conversations."""
    from core.groups import refresh_request_allowed
    from core.identity import USER_TOKEN_URL, creator_identity_cookies

    async def guard(route):
        request = route.request
        if refresh_request_allowed(request.method, request.url) or im_ui.saas_request_allowed(request.method, request.url):
            await route.continue_()
        else:
            await route.abort()

    # A new context blocks workers; the fallback neither opens a conversation
    # nor lets the page start a new outbound socket or messaging request.
    await page.route('**/*', guard)
    route_web_socket = getattr(page, 'route_web_socket', None)
    if route_web_socket is not None:
        await route_web_socket('**/*', im_ui.deny_refresh_socket)

    async def read_list():
        await page.goto(CHAT_PAGE_URL, wait_until="commit", timeout=25_000)
        if not _is_creator_page(page.url, chat=True):
            raise FriendRefreshError("私信页未停留在创作者中心，未保存本次登录。")
        await _wait_for_chat_or_login(page, timeout_seconds=20)
        if await im_ui.wait_for_saas_ui(page, timeout_ms=12_000, legacy_probe=lambda: _legacy_friend_ui_present(page)):
            if not await im_ui.activate_saas_filter(page, "friend", timeout_ms=12_000):
                raise FriendRefreshError("未确认新版私信页的会话筛选状态。")
            await _wait_for_saas_rows_or_empty(page, timeout_seconds=20)
            if not await im_ui.saas_filter_is_active(page, "friend"):
                raise FriendRefreshError("新版私信页的会话筛选状态已变化。")
        else:
            await _click_friends_tab(page)
            await _wait_for_friend_rows_or_empty(page, timeout_seconds=20)
        await _ensure_logged_in(page)
        if not _is_creator_page(page.url, chat=True):
            raise FriendRefreshError("私信页发生跳转，未保存本次登录。")

    try:
        await asyncio.wait_for(read_list(), timeout=45)
    except asyncio.TimeoutError as exc:
        raise FriendRefreshError("首页卡片未加载，备用私信页也未在时限内就绪。") from exc
    browser_cookies = creator_identity_cookies(await context.cookies([USER_TOKEN_URL]))
    try:
        trusted = await asyncio.to_thread(fetch_trusted_identity, browser_cookies)
    except IdentityUnavailable as exc:
        raise FriendRefreshError(str(exc), category=CATEGORY_IDENTITY_UNVERIFIED) from exc
    await _ensure_logged_in(page)
    if not _is_creator_page(page.url, chat=True):
        raise FriendRefreshError("私信页发生跳转，未保存本次登录。")
    return {"browser_trusted_uid": trusted["uid"]}


async def _fetch_account_friends_once(
    account,
    network_mode,
    *,
    auth_only=False,
    identity_timeout_ms=LOGIN_IDENTITY_TIMEOUT_MS,
    on_progress=None,
):
    cookies = list(account.get("cookies") or [])
    account_name = str(account.get("username") or account.get("unique_id") or "")
    playwright = browser = context = page = None
    lock_handle = lock_path = lock_token = None
    uid_collector = None
    cookie_session = None
    from core import tasks

    cookie_operations = set()
    cookie_owner_token = tasks._BROWSER_OPERATION_OWNER.set(cookie_operations)
    try:
        if browser_account_cleanup_blocked(account):
            raise FriendRefreshError(
                "浏览器清理尚未确认完成，账号已暂停刷新",
                category=CATEGORY_BROWSER_CLEANUP_BLOCKED,
            )
        # Reuse the account's persistent profile so the read drives the same
        # browser identity as the sender instead of a throwaway cookie context.
        # A pasted-cookie verification is intentionally isolated from that
        # profile, but it still holds the same account lock until all readers
        # and browser resources have acknowledged cleanup.
        fresh_login = auth_only and account.get("_fresh_login_verification") is True
        if fresh_login:
            profile_config = {"enabled": False}
        else:
            profile_config = normalize_persistent_profile_config(
                get_config(force_reload=True) or {}
            )
        # Non-persistent contexts can still leave a response-body task reading
        # from this account. They use the same lock as profiles so a second
        # refresh never starts an unlocked browser while cleanup is uncertain.
        lock_handle, lock_path, lock_token = await acquire_browser_account_lock(
            account, account_name
        )
        if profile_config["enabled"]:
            playwright, context, _profile_dir = await get_persistent_browser_context(
                account_profile_name(account),
                root=profile_config["root"],
                network_mode=network_mode,
            )
            # The profile helper owns generation-aware adoption/import. Do not
            # overwrite a normal persistent session with this call's stale row.
            from core.profile_cookies import prepare_profile_cookies
            from core.tasks import _run_browser_stage

            cookie_session = await _run_browser_stage(
                "seed_cookies",
                prepare_profile_cookies(context, account, profile_config, _profile_dir),
            )
        else:
            playwright, browser = await get_browser(
                GUI=False,
                network_mode=network_mode,
                profile_name=account_profile_name(account),
            )
            if fresh_login:
                # Pasted credentials have no stable account profile yet. Never
                # seed the check from a previous caller's "unknown" profile.
                context = await browser.new_context(service_workers="block", accept_downloads=False)
            else:
                context = await browser.new_context()
            await context.add_cookies(cookies)
        context.set_default_navigation_timeout(120000)
        context.set_default_timeout(120000)
        page = await context.new_page()

        if not auth_only:
            # The friend-list read must stay read-only on both page variants.
            # The SaaS page issues its own init/config POSTs; allow exactly
            # those plus the legacy chat reads, refuse every write.
            from core.im_ui import saas_request_allowed
            from core.groups import refresh_request_allowed

            async def guard_friend_refresh_routes(route):
                method = route.request.method
                url = route.request.url
                if refresh_request_allowed(method, url) or saas_request_allowed(method, url):
                    await route.continue_()
                else:
                    await route.abort()

            route = getattr(context, 'route', None)
            if route is not None:
                await route('**/*', guard_friend_refresh_routes)
            route_web_socket = getattr(context, 'route_web_socket', None)
            if route_web_socket is not None:
                await route_web_socket('**/*', im_ui.deny_refresh_socket)

        if auth_only:
            # Only the creator home page exposes the logged-in identity, and a
            # redirect away from it is itself proof that the session is invalid.
            await page.goto(CREATOR_HOME_URL, wait_until="commit", timeout=FRIEND_LIST_READY_TIMEOUT_SECONDS * 1000)
            identity = None
            verify_browser_identity = False
            last_identity_error = None
            for attempt in range(IDENTITY_READ_ATTEMPTS):
                # The first attempt gets the full render budget; the retry starts
                # from a reloaded page, so it gets the cold-render retry budget.
                budget_ms = (
                    identity_timeout_ms
                    if attempt == 0
                    else min(identity_timeout_ms, IDENTITY_RETRY_BUDGET_MS)
                )
                started_at = asyncio.get_running_loop().time()
                try:
                    identity = await collect_login_result(
                        page,
                        context,
                        timeout_ms=budget_ms,
                    )
                    break
                except FriendRefreshError:
                    raise
                except Exception as exc:
                    last_identity_error = exc
                    elapsed_ms = (asyncio.get_running_loop().time() - started_at) * 1000
                    if _left_creator_host(page):
                        # The page bounced away from the creator host: the session
                        # is not usable.
                        raise FriendRefreshError(
                            "Cookie 无法登录抖音创作者中心，请重新获取 Cookie",
                            category=CATEGORY_LOGIN_REQUIRED,
                        ) from exc
                    if classify_refresh_error(exc) == CATEGORY_LOGIN_REQUIRED:
                        # A visible login form is a real answer, not a slow page.
                        raise _with_category(exc, CATEGORY_LOGIN_REQUIRED) from exc
                    if fresh_login and str(exc) == CARD_NOT_READY_MESSAGE and _is_creator_page(page.url):
                        logger.info("Creator card unavailable during Cookie import; checking chat readiness and browser UID")
                        return await _verify_import_on_chat(page, context)
                    if str(exc) == CARD_NOT_READY_MESSAGE and account_uid(account):
                        # A missing home-page card is not an identity proof.
                        # Existing bound accounts can instead prove the browser
                        # session's UID after the private-message page loads.
                        identity = {
                            "unique_id": account_uid(account),
                            "display_id": str(account.get("display_id") or ""),
                            "username": account_name,
                        }
                        verify_browser_identity = True
                        logger.info("Creator card unavailable; checking bound browser identity on the chat page")
                        break
                    # Only a failure that came back quickly can be a transient
                    # blank render; a full-budget timeout means the card needs
                    # longer than the budget, and a shorter retry cannot fix that.
                    retryable = elapsed_ms < IDENTITY_RETRY_FAST_FAIL_MS
                    if attempt + 1 < IDENTITY_READ_ATTEMPTS and retryable:
                        logger.info(
                            "Identity read attempt %s failed after %sms (%s); reloading the creator page once",
                            attempt + 1,
                            round(elapsed_ms),
                            type(exc).__name__,
                        )
                        try:
                            await page.reload(
                                wait_until="commit",
                                timeout=min(
                                    FRIEND_LIST_READY_TIMEOUT_SECONDS,
                                    IDENTITY_RELOAD_TIMEOUT_SECONDS,
                                ) * 1000,
                            )
                        except Exception:
                            logger.debug("Creator page reload failed", exc_info=True)
                        continue
                    # Still on the creator host but the identity did not render: this
                    # is a slow or changed page, so let the caller try other routes
                    # instead of blaming the Cookie.
                    raise _with_category(exc, classify_refresh_error(exc)) from exc
            if identity is None:
                raise _with_category(
                    last_identity_error or RuntimeError("creator identity could not be read"),
                    classify_refresh_error(last_identity_error),
                )
            # Also require the friend private-message page to be readable, so a
            # session that cannot reach the friend list is not reported healthy.
            await page.goto(CHAT_PAGE_URL, wait_until="commit", timeout=FRIEND_LIST_READY_TIMEOUT_SECONDS * 1000)
            await _wait_for_chat_or_login(page)
            if verify_browser_identity:
                try:
                    chat_url = urlsplit(page.url)
                    chat_is_current = (
                        chat_url.scheme == "https"
                        and chat_url.hostname == "creator.douyin.com"
                        and chat_url.port in {None, 443}
                        and not chat_url.username and not chat_url.password
                        and chat_url.path.rstrip("/") == urlsplit(CHAT_PAGE_URL).path
                    )
                except ValueError:
                    chat_is_current = False
                if not chat_is_current:
                    raise FriendRefreshError("私信页跳转到其他页面，无法确认登录状态")
                browser_cookies = await context.cookies([
                    "https://creator.douyin.com/", "https://www.douyin.com/",
                ])
                try:
                    trusted = await asyncio.to_thread(fetch_trusted_identity, browser_cookies)
                except IdentityUnavailable as exc:
                    raise FriendRefreshError(str(exc), category=CATEGORY_IDENTITY_UNVERIFIED) from exc
                if trusted["uid"] != account_uid(account):
                    raise FriendRefreshError(
                        "登录浏览器身份与已绑定账号不一致，已停止验证",
                        category=CATEGORY_IDENTITY_CONFLICT,
                    )
                # An SPA shell alone is not a usable chat view. Read friend
                # readiness only after proving whose browser session it is.
                await _verify_bound_chat_list(page)
                if not _is_creator_page(page.url, chat=True):
                    raise FriendRefreshError("私信页发生跳转，无法确认登录状态。")
            return {
                # Page text only (handle or UID); not an identity proof.
                "unique_id": normalize_unique_id(identity.get("unique_id")),
                "display_id": str(identity.get("display_id") or ""),
                "username": str(identity.get("username") or "").strip(),
            }

        # Listen (never request) for the page's own friend-profile responses so
        # the read also learns each friend's uid.
        uid_collector = UserDetailCollector(account_name, purpose="refresh").attach(page)
        await page.goto(CHAT_PAGE_URL, wait_until="commit", timeout=FRIEND_LIST_READY_TIMEOUT_SECONDS * 1000)
        await asyncio.sleep(1)

        if session_check.has_conflict(account):
            raise FriendRefreshError("账号存在身份冲突，请重新登录。", category=CATEGORY_IDENTITY_CONFLICT)
        if account_uid(account):
            try:
                await session_check.verify_browser(context, account)
            except session_check.SessionError as exc:
                raise FriendRefreshError(str(exc), category=exc.category) from exc
        friends = await collect_friend_names(page, on_progress=on_progress)
        if not isinstance(friends, FriendScanResult):
            friends = FriendScanResult(friends)
        await uid_collector.drain(timeout=UID_DRAIN_TIMEOUT_SECONDS)
        friends.finish_identities(uid_collector, account)
        logger.info(
            "Friend uid collection account=%s responses=%s parsed=%s uids=%s errors=%s",
            account_name or "unknown",
            friends.uid_summary.get("responses"),
            friends.uid_summary.get("parsed"),
            len(friends.uid_entries),
            friends.uid_summary.get("errors") or "-",
        )
        # A list read does not prove the current account UID. Preserve browser
        # rotations in the profile, but do not publish this unverified snapshot.
        return friends
    except RuntimeError:
        raise
    except Exception as exc:
        raise RuntimeError(f"刷新好友列表失败，请重试：{exc}") from exc
    finally:
        try:
            collector_complete, collector_cancelled = await close_uid_collectors(uid_collector)
            resources_complete, resource_cancelled = await _close_friend_refresh_resources(
                page, context, browser, playwright
            )
            pending_cookie_operations = any(not task.done() for task in cookie_operations)
            if lock_handle is not None:
                if collector_complete and resources_complete and not resource_cancelled and not pending_cookie_operations:
                    try:
                        release_browser_account_lock(
                            lock_handle, lock_path, lock_token, account_name
                        )
                    except Exception:
                        logger.debug("Failed to release friend refresh account lock", exc_info=True)
                else:
                    retain_browser_account_lock_for_cleanup(
                        account, lock_handle, lock_path, lock_token, account_name
                    )
            if collector_cancelled or resource_cancelled:
                raise asyncio.CancelledError
            if not collector_complete:
                raise FriendRefreshError(
                    "浏览器 UID 读取器未停止，账号已暂停刷新",
                    category=CATEGORY_BROWSER_CLEANUP_BLOCKED,
                )
        finally:
            tasks._BROWSER_OPERATION_OWNER.reset(cookie_owner_token)


async def verify_account_session(account, *, auth_only=False, network_mode=None):
    """Verify a stored cookie set by actually loading the friend chat page.

    Returns ``{"verified": True, "friends": [...], "identity": {...}}`` when the
    login state is usable. Raises :class:`FriendRefreshError` with a user
    actionable category when the login state is not usable or the page could not
    be read.
    """
    cookies = list(account.get("cookies") or [])
    if not cookies:
        raise FriendRefreshError(
            "账号没有保存 Cookie，无法验证登录态",
            category=CATEGORY_LOGIN_REQUIRED,
        )

    modes = [network_mode] if network_mode else douyin_network_modes()
    last_category = CATEGORY_NETWORK_UNAVAILABLE
    last_error = None
    for mode in modes:
        try:
            payload = await _fetch_account_friends_once(
                account,
                mode,
                auth_only=auth_only,
            )
        except FriendRefreshError as exc:
            if exc.category in {CATEGORY_LOGIN_REQUIRED, CATEGORY_BROWSER_CLEANUP_BLOCKED, "browser_dialog_blocked"}:
                raise
            if exc.category == CATEGORY_STRUCTURE_CHANGED:
                # The page loaded on the creator host but its DOM never rendered
                # the account card; another egress route cannot change that, so
                # stop here instead of doubling the wait for the same answer.
                raise FriendRefreshError(
                    f"无法读取好友私信页，无法验证登录态：{exc}",
                    category=CATEGORY_STRUCTURE_CHANGED,
                ) from exc
            last_category = exc.category
            last_error = exc
            logger.warning("Session verification route=%s failed: %s", mode, exc)
            continue
        except RuntimeError as exc:
            # Raw failures carry their category as an attribute when the detector
            # already knows it; re-deriving it from the text alone would ignore
            # that and, for example, burn the other egress route on a page problem.
            attached = getattr(exc, "category", None)
            last_category = attached or classify_refresh_error(exc)
            if last_category == CATEGORY_LOGIN_REQUIRED:
                raise FriendRefreshError(
                    str(exc),
                    category=CATEGORY_LOGIN_REQUIRED,
                ) from exc
            if attached == CATEGORY_STRUCTURE_CHANGED or _looks_like_structure_failure(exc):
                # The page loaded on the creator host but its DOM never rendered
                # the account card; another egress route cannot change that, so
                # stop here instead of doubling the wait for the same answer.
                raise FriendRefreshError(
                    f"无法读取好友私信页，无法验证登录态：{exc}",
                    category=CATEGORY_STRUCTURE_CHANGED,
                ) from exc
            last_error = exc
            logger.warning("Session verification route=%s failed: %s", mode, exc)
            continue
        except Exception as exc:
            last_category = classify_refresh_error(exc)
            last_error = exc
            logger.warning("Session verification route=%s failed: %s", mode, exc)
            continue
        if auth_only:
            identity = dict(payload or {})
            friends = []
        else:
            friends = list(payload or [])
            identity = {}
        logger.info(
            "Session verification route=%s identity=%s",
            mode,
            "resolved" if identity.get("unique_id") else "unresolved",
        )
        return {
            "verified": True,
            "friends": friends,
            "identity": identity,
        }

    raise FriendRefreshError(
        f"无法读取好友私信页，无法验证登录态：{last_error}",
        category=last_category,
    )


STRUCTURE_ERROR_MARKERS = (
    "did not become ready",
    "did not load",
    "dom=",
    "好友列表已加载但未找到",
    "未找到好友列表滚动容器",
    "未找到朋友私信标签",
)

NETWORK_ERROR_MARKERS = (
    "timeout",
    "timed out",
    "net::",
    "err_",
    "proxy",
    "connection",
    "connect",
    "dns",
    "目标计算机积极拒绝",
    "network",
    "网络",
)

LOGIN_ERROR_MARKERS = ("login", "cookie", "scan", "登录", "扫码")


def _with_category(error, category):
    """Attach a category to an error without losing its type or message."""
    if category == CATEGORY_LOGIN_REQUIRED:
        return FriendRefreshError(str(error), category=category)
    try:
        setattr(error, "category", category)
        return error
    except (AttributeError, TypeError):
        return FriendRefreshError(str(error), category=category)


def _left_creator_host(page):
    """True when the page is no longer on the Douyin creator host."""
    try:
        current_url = str(page.url or "")
    except Exception:
        return False
    if not current_url:
        return False
    # A failed load leaves Chromium on its own error or blank page; that is a
    # network problem, not a redirect to the login page.
    if current_url.startswith(("chrome-error://", "about:")):
        return False
    return "creator.douyin.com" not in current_url


def _looks_like_structure_failure(exc):
    """True when the message itself names a page or DOM problem.

    ``classify_refresh_error`` falls back to the structure category for text it
    does not recognise, so an explicit marker check keeps an unknown error from
    skipping the remaining egress routes.
    """
    text = str(exc or "").lower()
    return any(marker in text for marker in STRUCTURE_ERROR_MARKERS)


def classify_refresh_error(exc):
    """Map a refresh failure to one of the three user-facing categories.

    Categories are attached where the failure is detected; this helper only
    classifies raw/unknown errors, and it distinguishes a loaded page with
    missing DOM from a transport failure.
    """
    if isinstance(exc, FriendRefreshError):
        return exc.category
    text = str(exc or "").lower()
    if any(marker in text for marker in STRUCTURE_ERROR_MARKERS):
        return CATEGORY_STRUCTURE_CHANGED
    if any(marker in text for marker in LOGIN_ERROR_MARKERS):
        return CATEGORY_LOGIN_REQUIRED
    if any(marker in text for marker in NETWORK_ERROR_MARKERS):
        return CATEGORY_NETWORK_UNAVAILABLE
    return CATEGORY_STRUCTURE_CHANGED


async def fetch_account_friends(account, on_progress=None):
    cookies = list(account.get("cookies") or [])
    if not cookies:
        raise FriendRefreshError(
            "account has no cookies; scan login QR code first",
            category=CATEGORY_LOGIN_REQUIRED,
        )

    modes = douyin_network_modes()
    last_error = None
    for index, network_mode in enumerate(modes):
        try:
            payload = await _fetch_account_friends_once(
                account, network_mode, on_progress=on_progress
            )
            friends = list(payload or [])
            complete = bool(getattr(payload, "complete", False))
            reason = str(getattr(payload, "reason", "") or "")
            logger.info(
                "Friend refresh account=%s route=%s count=%s complete=%s "
                "reason=%s attempt=%s/%s",
                account.get("username") or account.get("unique_id") or "unknown",
                network_mode,
                len(friends),
                complete,
                reason or "-",
                index + 1,
                len(modes),
            )
            if friends or index == len(modes) - 1:
                return FriendScanResult(
                    friends,
                    complete=complete,
                    reason=reason,
                    uid_entries=getattr(payload, "uid_entries", ()) or (),
                    uid_summary=getattr(payload, "uid_summary", None),
                )
            logger.warning(
                "Friend refresh route=%s returned zero friends; trying next route",
                network_mode,
            )
        except FriendRefreshError as exc:
            if exc.category in {CATEGORY_LOGIN_REQUIRED, CATEGORY_BROWSER_CLEANUP_BLOCKED,
                                CATEGORY_IDENTITY_CONFLICT, "browser_dialog_blocked"}:
                raise
            last_error = exc
            logger.warning("Friend refresh route=%s failed; trying next route: %s", network_mode, exc)
        except RuntimeError as exc:
            category = classify_refresh_error(exc)
            if category == CATEGORY_LOGIN_REQUIRED:
                raise FriendRefreshError(str(exc), category=category) from exc
            last_error = _with_category(exc, category)
            logger.warning("Friend refresh route=%s failed; trying next route: %s", network_mode, exc)
        except Exception as exc:
            last_error = _with_category(exc, classify_refresh_error(exc))
            logger.warning("Friend refresh route=%s failed; trying next route: %s", network_mode, exc)
    raise FriendRefreshError(
        f"friend refresh failed after routes {modes}: {last_error}",
        category=classify_refresh_error(last_error),
    )

