"""Synthetic dispatch events and read-only browser fixtures, no live accounts."""
import asyncio
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from core import friend_chat_guard, receipt_recheck as recheck, streak_state, tasks, unified_schedule
from tests.test_browser_stage_timeouts import flow
from tests.test_observer_owned_lifecycle import _Session
from tests.test_receipt_recheck import TARGET, REF, account_fixture, write_users, read_users


@pytest.mark.asyncio
async def test_8610_stops_remaining_targets_and_survives_account_reload():
    with flow() as (user, page, context, browser, chat, release, run):
        user.update(account_ref='test', login_generation='g1')
        receipt = {'call': 'message_send', 'httpStatus': 200, 'ok': False,
                   'rejection': {'key': 'status_code', 'value': 8610}}
        tasks.start_im_send_observer.return_value.return_value = {
            'enabled': True, 'send_response_seen': True, 'send_request_seen': True,
            'send_receipt': receipt}
        await run()
        chat.press.assert_awaited_once_with('Enter')
        saved = deepcopy(user)
        now = datetime.now(timezone.utc)
        assert streak_state.platform_risk_active(saved, now)
        assert not tasks._browser_prelaunch_targets(saved, ['second'], True)
        assert unified_schedule._account_block(saved, now.date(), now) == 'platform_risk'
        assert not tasks._mark_browser_target_in_flight(saved, 'second', run_id='retry', allow_retry=True)
        assert saved['failure_queue']['first']['category'] == 'send_rejected'
        assert not streak_state.platform_risk_active({'account_ref':'other'}, now)


@pytest.mark.asyncio
async def test_dry_run_blocks_browser_and_unified_guard_always_on(monkeypatch):
    monkeypatch.setenv('SPARKFLOW_UNIFIED_SCHEDULE', '1')
    monkeypatch.delenv('SPARKFLOW_FRIEND_GUARD', raising=False)
    assert friend_chat_guard.guard_enabled()
    with patch.object(tasks, '_run_browser_tasks', AsyncMock()) as send:
        await tasks.run_browser_tasks({'protocolDryRun': True}, [{'_personal_scope': {}}], allow_retry=True)
        send.assert_not_awaited()
    with patch.object(tasks, 'get_config', return_value={'protocolDryRun': True}):
        editor = AsyncMock()
        assert not await tasks._dispatch_browser_enter_if_current({}, editor, TARGET)
        editor.press.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('duplicate', [False, True])
async def test_only_unique_exact_send_endpoint_can_confirm(duplicate):
    page, session = MagicMock(), _Session()
    page.context.new_cdp_session = AsyncMock(return_value=session)
    session.release_body.set()
    summary = await tasks.start_im_send_observer(page, 'offline', 'fixture')
    url = 'https://imapi.douyin.com/v1/message/send'
    urls = ['https://example.invalid/?return=/v1/message/send', url + '_other', url + '?aid=1']
    if duplicate:
        urls.append(url)
    for i, endpoint in enumerate(urls):
        rid = str(i)
        session.handlers['Network.requestWillBeSent'](
            {'requestId':rid, 'request':{'url':endpoint,'method':'POST'}})
        session.handlers['Network.responseReceived'](
            {'requestId':rid, 'response':{'url':endpoint,'status':200}})
        session.handlers['Network.loadingFinished']({'requestId':rid})
        await asyncio.sleep(0)
    result = await summary(.05)
    assert sum(e['kind']=='request' and e['call']=='message_send' for e in result['events']) == (2 if duplicate else 1)
    assert streak_state.receipt_is_strong(result['send_receipt']) is (not duplicate)
    assert session.detach_calls == 1


@pytest.mark.asyncio
async def test_observer_detaches_on_early_exit():
    with flow() as (user, page, context, browser, chat, release, run):
        with patch.object(tasks, '_persist_browser_pre_enter_unknown', return_value=False):
            await run()
        tasks.start_im_send_observer.return_value.assert_awaited_once_with(extra_wait_seconds=0)
        chat.press.assert_not_awaited()


def test_native_pending_readback_and_manual_reset(tmp_path, monkeypatch):
    account = account_fixture()
    account['message_history'] = {}
    account['target_states'] = {}
    user = deepcopy(account)
    now = datetime.now(timezone.utc)
    ms = int(now.timestamp() * 1000)
    monkeypatch.setattr(tasks, 'update_user_data', lambda fn, **kw: fn([account])[0])
    monkeypatch.setattr(tasks, 'get_userData', lambda **kw: [deepcopy(account)])
    assert tasks._persist_browser_pre_enter_unknown(user, TARGET, '', now.isoformat())
    msg = '[互动表情:比心]'
    old = {'createdMs':ms-6000, 'clientId':'prev','emoji':'比心'}
    new = {'createdMs':ms, 'clientId':'new-id','emoji':'比心'}
    assert not recheck.new_native_emoji([old], [old], '比心', ms)
    assert not recheck.new_native_emoji([old], [new,new], '比心', ms)
    assert not recheck.new_native_emoji([old], [new], '续火花', ms)
    found = recheck.new_native_emoji([old], [old,new], '比心', ms)
    assert found
    tasks._record_native_pending(user, TARGET, msg, ms, found)
    assert streak_state.is_sent_unverified(account, TARGET, now)
    assert tasks.manual_send_bucket(account, TARGET, now) == 'review'
    assert streak_state.history_entry(account,TARGET,now.tzinfo)['confirmationSource'] == 'native_emoji_pending'
    job, = account[recheck.QUEUE_KEY].values()
    assert 'new-id' not in str(job) and '比心' not in str(job)
    assert not recheck.match_metadata(job, [new], account=account)
    seen = dict(new, serverId='accepted-019')
    for wrong in [dict(seen, emoji=None), dict(seen, emoji='续火花'),
                  dict(seen, createdMs=ms-30000), dict(seen, serverId='new-id'), dict(seen, clientId='unrelated')]:
        assert not recheck.match_metadata(job, [wrong], account=account)
    evidence = recheck.match_metadata(job, [seen], account=account)
    assert evidence
    due = datetime.fromisoformat(job['dueAt']) + timedelta(seconds=1)
    for reset in (True, False):
        path = tmp_path / f'{reset}.json'
        write_users(path,[account])
        claim = recheck.claim_due_job(path=path, now=due)
        assert claim
        if reset:
            current = read_users(path)
            current[0]['target_states'][REF]['resetAt'] = due.isoformat()
            write_users(path, current)
        assert recheck.confirm_job_cas(claim, evidence, now=due) is (not reset)
        result = read_users(path)[0]
        assert streak_state.is_send_confirmed(result, TARGET, due) is (not reset)
        if not reset:
            assert streak_state.history_entry(result,TARGET,due.tzinfo)['confirmationSource'] == 'native_emoji_history'


@pytest.mark.asyncio
async def test_native_snapshot_matches_only_an_own_preset_image():
    from playwright.async_api import async_playwright
    async with async_playwright() as driver:
        browser = await driver.chromium.launch()
        page = await browser.new_page()
        await page.set_content('<div id="sub-app"><div class="componentsRightPanelwrapper">'
                               '<div data-e2e="msg-item-content"><img alt="比心" width=32 height=32></div></div></div>')
        await page.evaluate("""() => {
          const node = document.querySelector('[data-e2e]');
          const root = {stateNode:{}};
          root.stateNode.current = root;
          const message = {createdAt:new Date(), isFromMe:true, clientId:'client', serverId:'123'};
          node.__reactFiber$demo = root.child = {return:root,stateNode:node,memoizedProps:{message}};
          window.fixtureMessage = message;
        }""")
        assert (await recheck.native_snapshot(page))[0]['emoji'] == '比心'
        await page.evaluate("document.querySelector('[data-e2e]').append('mixed')")
        assert (await recheck.native_snapshot(page))[0]['emoji'] is None
        await page.evaluate("document.querySelector('[data-e2e]').lastChild.remove()")
        await page.evaluate('fixtureMessage.serverId=Number.MAX_SAFE_INTEGER + 1')
        assert (await recheck.native_snapshot(page))[0]['serverId'] is None
        await page.evaluate("delete fixtureMessage.serverId; fixtureMessage.messageId='local'")
        assert (await recheck.native_snapshot(page))[0]['serverId'] is None
        await page.evaluate('fixtureMessage.isFailed=true')
        assert (await recheck.native_snapshot(page))[0]['emoji'] is None
        await page.evaluate('fixtureMessage.isFromMe=false')
        assert await recheck.native_snapshot(page) == []
        await browser.close()


def test_pre_upgrade_8610_receipt_stops_all_targets_until_next_day(monkeypatch):
    from core import refusal_retry
    from tests.test_refusal_retry import refused_8610, NOW, WINDOW
    monkeypatch.setenv("SPARKFLOW_TIMEZONE", "Asia/Shanghai")
    monkeypatch.setenv("SPARKFLOW_FALLBACK_PHASE", "1")
    account = refused_8610()
    account['targets'].append("other")
    now = NOW.replace(hour=17)
    assert not refusal_retry.explicit_retryable_rejection(account, "friend", now)
    assert not refusal_retry.eligible(account, "friend", now)
    assert streak_state.platform_risk_active(account, now)
    assert not tasks._select_due_targets(account, WINDOW, now)[0]
    assert not streak_state.platform_risk_active(account, now + timedelta(days=1))


@pytest.mark.asyncio
async def test_ignore_early_sends_and_preserve_8610_over_ambiguous_success():
    page, session = MagicMock(), _Session()
    page.context.new_cdp_session = AsyncMock(return_value=session)

    async def send(method, params=None):
        if method == "Network.getResponseBody":
            return {"body": '{"status_code":8610}' if params["requestId"] == "risk" else '{"status_code":0}'}
        return {}

    session.send = send
    window = asyncio.Event()
    summary = await tasks.start_im_send_observer(page, 'offline', 'fixture', dispatch_window=window)
    url = 'https://imapi.douyin.com/v1/message/send'
    for rid in ('early', 'risk', 'other'):
        if rid == 'risk':
            window.set()
        session.handlers['Network.requestWillBeSent'](
            {'requestId': rid, 'request': {'url': url, 'method': 'POST'}})
        session.handlers['Network.responseReceived'](
            {'requestId': rid, 'response': {'url': url, 'status': 200}})
        session.handlers['Network.loadingFinished']({'requestId': rid})
    result = await summary(.1)
    assert sum(event['kind'] == 'request' for event in result['events']) == 2
    assert result['ambiguous_send']
    assert streak_state.platform_refusal(result['send_receipt'])


@pytest.mark.asyncio
async def test_failed_cdp_setup_detaches_without_requiring_observer():
    page, session = MagicMock(), _Session()
    page.context.new_cdp_session = AsyncMock(return_value=session)
    session.send = AsyncMock(side_effect=RuntimeError("offline"))
    summary = await tasks.start_im_send_observer(page, "offline", "fixture")
    assert not (await summary())["enabled"]
    assert session.detach_calls == 1


@pytest.mark.asyncio
async def test_ordinary_emoji_uses_text_observer_and_keeps_strong_receipt():
    from core import interactive_emoji
    from core.msg_builder import using_message_config
    from tests.test_review_emoji_dispatch import OPTIONS
    with flow() as (user, page, context, browser, chat, release, run), using_message_config(OPTIONS), \
            patch.object(interactive_emoji, 'open_picker', AsyncMock()) as picker:
        user['targets'] = ['first']
        tasks.build_message.return_value = '😊'
        tasks.start_im_send_observer.return_value.return_value = {
            'enabled': True, 'send_request_seen': True, 'send_response_seen': True,
            'send_receipt': {'call': 'message_send', 'ok': True, 'httpStatus': 200, 'protoOk': True}}
        await run()
        picker.assert_not_awaited()
        chat.type.assert_awaited_once_with('😊', delay=50)
        chat.press.assert_awaited_once_with('Enter')
        tasks.start_im_send_observer.return_value.assert_awaited_once_with()
        assert streak_state.is_send_confirmed(user, 'first', datetime.now(timezone.utc))


@pytest.mark.asyncio
@pytest.mark.parametrize("exception", [RuntimeError("page closed"), tasks.BrowserStageTimeout("confirm_message")])
async def test_page_confirmation_error_cannot_discard_known_risk(exception):
    with flow() as (user, page, context, browser, chat, release, run):
        tasks.start_im_send_observer.return_value.return_value = {
            "enabled": True, "send_request_seen": True, "send_response_seen": True,
            "send_receipt": {"call": "message_send", "ok": False,
                             "rejection": {"key": "status_code", "value": 8610}}}
        tasks.confirm_message_sent.side_effect = exception
        await run()
        chat.press.assert_awaited_once_with("Enter")
        assert streak_state.platform_risk_active(user)
        assert user["failure_queue"]["first"]["category"] == "send_rejected"
