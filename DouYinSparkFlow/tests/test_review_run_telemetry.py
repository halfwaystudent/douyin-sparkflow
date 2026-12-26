"""Local audit regressions; no network, browser, or account store required."""
import asyncio
import json
from unittest.mock import AsyncMock, Mock, patch

from core import send_run_telemetry as telemetry, tasks


def test_run_without_sending_has_its_own_status(monkeypatch):
    monkeypatch.setenv('SPARKFLOW_RECOVERY_PASS', '1')
    monkeypatch.delenv('SPARKFLOW_RECONCILE_ONLY', raising=False)
    monkeypatch.setattr(tasks, '_run_tasks_impl', AsyncMock(return_value='skipped_no_runnable_accounts'))
    log = Mock()
    monkeypatch.setattr(tasks, 'logger', log)
    assert asyncio.run(tasks.runTasks()) == 'skipped_no_runnable_accounts'
    msg, raw = log.info.call_args.args
    assert msg == 'Send task telemetry v1 %s'
    assert json.loads(raw) == {'event':'task_finished','mode':'scheduled_recovery','status':'skipped_no_runnable_accounts','browser_evidence':{}}


def test_task_events_never_record_inputs_or_invent_confirmation(monkeypatch):
    log = Mock()
    monkeypatch.setattr(tasks, 'logger', log)
    private = 'private@example.invalid raw-cookie-value'

    async def impl():
        telemetry.emit(log, 'account_failure', mode='scheduled', category='browser_stage_timeout',
                       stage=telemetry.browser_failure_stage('browser_stage_timeout stage=login_check ' + private),
                       target_count=4)
        telemetry.note('explicit_rejection')
        return 'completed'

    monkeypatch.setattr(tasks, '_run_tasks_impl', impl)
    assert asyncio.run(tasks.runTasks()) == 'completed'
    records = [json.loads(c.args[1]) for c in log.info.call_args_list]
    assert records[0]['stage'] == 'login_check' and records[0]['target_count'] == 4
    assert records[1]['browser_evidence'] == {'account_failure':1,'explicit_rejection':1}
    assert private not in str(records)


def test_broken_telemetry_sink_does_not_fail_sender(monkeypatch):
    monkeypatch.setattr(tasks, '_run_tasks_impl', AsyncMock(return_value='completed'))
    monkeypatch.setattr(tasks, 'logger', Mock(info=Mock(side_effect=OSError('full'))))
    assert asyncio.run(tasks.runTasks()) == 'completed'


def test_capacity_denial_defers_without_sticky_cleanup_or_account_cooldown():
    from core.browser_capacity import BrowserCapacityUnavailable
    from tests.test_browser_stage_timeouts import flow

    with flow() as (user, page, context, browser, chat, release, run):
        user['targets'] = ['first']
        with patch.object(tasks, 'get_browser', AsyncMock(side_effect=BrowserCapacityUnavailable('capacity_busy'))), \
                patch.object(tasks, '_persist_account_send_failure') as failure, \
                patch.object(telemetry, 'emit') as emit:
            asyncio.run(run())
        chat.press.assert_not_awaited()
        release.assert_called_once()
        failure.assert_not_called()
        assert not tasks._BLOCKED_BROWSER_LOCKS
        assert any(c.args[1] == 'account_deferred' and c.kwargs['category'] == 'browser_capacity'
                   for c in emit.call_args_list)
