"""Native emoji plan and browser sender contracts; no real send or network."""
from contextlib import ExitStack
from unittest.mock import ANY, AsyncMock, Mock, patch

import pytest

from core import interactive_emoji, personal_streak, protocol_dispatch, tasks
from core.msg_builder import build_message_candidates, using_message_config
from tests.test_browser_stage_timeouts import flow


OPTIONS = {'interactiveEmojiTemplates': True, 'literalMessageTemplates': True,
           'sendStrategy': {'messageVariants': ['[互动表情:续火花]', '你好']}}


def test_allowlisted_emoji_requires_explicit_native_configuration():
    assert build_message_candidates(OPTIONS) == ['[互动表情:续火花]', '你好']
    assert interactive_emoji.configured(OPTIONS)
    assert not interactive_emoji.configured({'messageTemplate': '[互动表情:续火花]'})
    assert {interactive_emoji.label_for(s) for s in ('[互动表情:续火花]', '[互动表情:比心]', '[互动表情:在干嘛]')} == set(interactive_emoji.LABELS)
    assert interactive_emoji.label_for('你好[互动表情:续火花]') is None
    assert interactive_emoji.label_for('[互动表情:摇骰子]') is None


@pytest.mark.parametrize('message', ['[互动表情:摇骰子]', '你好[互动表情:续火花]', '[互动表情:比心][互动表情:在干嘛]'])
def test_malformed_native_marker_rejected_before_storage(message):
    with pytest.raises(ValueError, match='互动表情请独占一行'):
        personal_streak.save_preferences({}, enabled=False, at_time='10:00', timezone_name='Asia/Shanghai',
                                         messages=[message], account_ref='fixture')


@pytest.mark.asyncio
async def test_protocol_dry_run_never_falls_back_to_real_browser_and_normal_sender_routes_emoji():
    scoped = [{'account_ref': 'fixture', '_personal_scope': {}}]
    with patch.object(tasks, 'run_browser_tasks', new_callable=AsyncMock) as browser:
        assert tasks._split_sender_modes(OPTIONS, scoped) == ([], scoped)
        assert await protocol_dispatch.run_protocol_tasks(dict(OPTIONS, protocolDryRun=True), scoped, None) == []
        browser.assert_not_awaited()
        await protocol_dispatch.run_protocol_tasks(OPTIONS, scoped, None, run_id='fixture')
        browser.assert_awaited_once_with(OPTIONS, scoped, run_id='fixture', allow_retry=False)


@pytest.mark.parametrize('summary,stage', [
    ({'passive_diagnostics': {'events': [{'call': 'read_index'}]}}, 'no_send_observed'),
    ({'passive_diagnostics': {'context_send_requests': 1}}, 'context_send_only'),
    ({'send_request_seen': True}, 'page_send_request_only'),
    ({'send_request_seen': True, 'send_response_seen': True}, 'send_response_observed'),
])
def test_native_observation_distinguishes_transport_from_queries(summary, stage):
    assert interactive_emoji.observation_stage(summary) == stage


@pytest.mark.asyncio
@pytest.mark.parametrize('receipt, accepted', [
    ({'call':'message_send','httpStatus':200,'ok':True,'protoOk':True}, True),
    ({}, False),
    (None, False),
    ({'call':'message_send','httpStatus':200,'ok':False,'rejection':{'key':'status_code','value':8610}}, False),
])
async def test_native_click_no_typing_and_receipt_driven_outcome(receipt, accepted):
    with flow() as (user, page, context, browser, chat, release, run), ExitStack() as stack:
        user['targets'] = ['first']
        events = []
        click = AsyncMock(side_effect=lambda *a: events.append('click') or True)
        before = lambda *a: events.append('barrier') or True
        observe = AsyncMock(return_value=AsyncMock(return_value={
            'enabled': receipt is not None, 'send_response_seen': bool(receipt),
            'send_request_seen': bool(receipt), 'send_receipt': receipt or {},
        }))
        for name, mock in {
            'locate_chat_input': AsyncMock(return_value=(chat, tasks._SAAS_CHAT_INPUT_SELECTOR)),
            'build_message': lambda **k: '[互动表情:续火花]',
            '_mark_browser_target_in_flight': lambda *a, **k: True,
            '_persist_browser_pre_enter_unknown': before,
            'start_im_send_observer': observe,
            '_record_native_pending': Mock(),
            '_persist_browser_send_success': Mock(),
            '_persist_browser_send_failure': Mock(),
        }.items():
            stack.enter_context(patch.object(tasks, name, mock))
        stack.enter_context(using_message_config(OPTIONS))
        stack.enter_context(patch.object(tasks.saas_editor, 'read_state', AsyncMock(return_value='empty')))
        stack.enter_context(patch.object(interactive_emoji, 'open_picker', AsyncMock(return_value=True)))
        stack.enter_context(patch.object(interactive_emoji, 'dismiss_picker', AsyncMock()))
        stack.enter_context(patch.object(tasks.friend_chat_guard, 'click_interactive_emoji', click))
        await run()
        assert events == ['barrier', 'click']
        observe.assert_awaited_once_with(
            page, user['username'], 'first', projection_key=None, dispatch_window=ANY)
        assert observe.await_args.kwargs['dispatch_window'].is_set()
        observe.return_value.assert_awaited_once_with(extra_wait_seconds=interactive_emoji.RECEIPT_WAIT_SECONDS)
        chat.type.assert_not_awaited()
        chat.press.assert_not_awaited()
        tasks.confirm_message_sent.assert_not_awaited()
        if accepted:
            assert tasks._persist_browser_send_success.call_count == 1
            assert tasks._persist_browser_send_success.call_args.kwargs['dom_bubble_seen'] is False
            assert not tasks._persist_browser_send_failure.called
        elif not receipt:
            tasks._record_native_pending.assert_called_once()
            tasks._persist_browser_send_success.assert_not_called()
            tasks._persist_browser_send_failure.assert_not_called()
        else:
            tasks._record_native_pending.assert_not_called()
            assert not tasks._persist_browser_send_success.called
            assert tasks._persist_browser_send_failure.call_count == 1
            assert tasks._persist_browser_send_failure.call_args.kwargs['override_sent_unverified'] is bool(receipt)
