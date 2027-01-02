"""Pure display projection for the simplified dashboard. Never dispatches or mutates state."""

from datetime import datetime
from zoneinfo import ZoneInfo

from core import personal_streak, send_pause, streak_state, tasks
from webui.lite import single_send_disabled_message
from webui.text_clean import clean_display_name


def binding_stamp(account, target_name):
    """Canonical retry form stamp, identical to route validation (webui.lite.binding_stamp)."""
    from webui.lite import binding_stamp as _canonical
    return _canonical(account, target_name)


def flame_sub_text(flame_state, flame_days, recover_remaining, key, stale=False):
    if flame_state == 1:
        return '今日已续上'
    if flame_state == 2:
        return '已发送，等对方回' if key == 'confirmed' else '今日待互动'
    if flame_state == 3:
        if recover_remaining is not None:
            return f'断火恢复 · 剩余 {int(recover_remaining)} 天'
        return '断火恢复窗口'
    if stale:
        return '火苗状态待同步'
    return '未同步到火苗状态'


def sent_message_text(key, entry):
    """Actual recorded message for today's delivered buckets only (never error text)."""
    if key not in ('confirmed', 'receipt_only', 'page_echo'):
        return ''
    raw = str((entry or {}).get('message') or '').strip()
    if not raw:
        return ''
    if raw.startswith('[互动表情:') and raw.endswith(']'):
        inner = raw[len('[互动表情:'):-1].strip()
        return f'互动表情 · {inner}' if inner else raw
    return raw


def _human_sub(key, cat):
    if key in ('confirmed',):
        return '回执已确认送达'
    if key == 'receipt_only':
        return '已收到发送回执'
    if key == 'failed':
        return f'原因：{(cat or "发送异常")[:10]}'
    if key == 'page_echo':
        return '原因：仅页面回显'
    if key == 'unconfirmed':
        return '原因：结果待核验'
    if key == 'account_blocked':
        return f'原因：{(cat or "账号暂停")[:10]}'
    if key in ('pending', 'unprocessed'):
        return '等待窗口发送'
    return '暂无今日记录'


def _full_reason(key, entry, can_retry):
    cat = entry.get('categoryLabel') or ''
    reason_disp = entry.get('reasonDisplay') or ''
    skip = entry.get('skipReason') or ''
    if key == 'confirmed':
        return '已收到平台确认回执（强确认），今日发送完成。'
    if key == 'receipt_only':
        return '平台已接受消息并返回回执，尚未核对到页面气泡确认。'
    if key == 'failed':
        base = reason_disp or (f'平台或浏览器返回：{cat}' if cat else '本次发送返回异常，未确认送达。')
        recovery = (entry.get('recovery') or {}).get('message') or ''
        return base + (f'（{skip}）' if skip and skip not in base else '') + recovery
    if key == 'page_echo':
        return '页面看到了刚发出的消息，但未拿到平台确认回执。为避免重复发送，请先核对聊天记录。'
    if key == 'unconfirmed':
        return '本次是否送达尚未确认。请先核对聊天记录，避免重复发送。'
    if key == 'account_blocked':
        base = skip or reason_disp or '该目标未执行发送，账号当前处于暂停状态。'
        return f'{cat or "账号暂停"}：{base}' if cat and cat not in base else base
    if key in ('pending', 'unprocessed'):
        return '尚未提交发送。' + ('可以在下方单独提前发送。' if can_retry else '')
    return '今天还没有这条目标的发送记录。'


def _bucket_map(row):
    mapping = {}
    for key in (
        'confirmed', 'receipt_only', 'page_echo', 'unconfirmed',
        'failed', 'account_blocked', 'pending', 'unprocessed',
    ):
        for entry in row.get(key + '_targets', []) or []:
            t = entry.get('target')
            if t not in mapping:
                mapping[t] = (key, entry)
    return mapping


def _safe_base_rows(accounts, snapshot, config, running, unified):
    now = datetime.now(tasks._schedule_timezone(config))
    groups = []
    if unified:
        try:
            groups = personal_streak.account_groups(config, accounts, manual=True)
        except Exception:
            groups = []
    zones = {item['account_ref']: tasks._schedule_timezone(cfg) for cfg, rows in groups for item in rows if item.get('account_ref')}
    paused = bool(config.get('protocolDryRun')) or bool(send_pause.should_pause_sending(now=now))
    rows = {r.get('account_ref'): r for r in (snapshot.get('accounts') or []) if r.get('account_ref')}
    output = []
    for account in accounts or []:
        ref = account.get('account_ref') or ''
        row = rows.get(ref, {})
        try:
            local = now.astimezone(zones.get(ref) or tasks._schedule_timezone(config))
        except Exception:
            local = now
        bmap = _bucket_map(row)
        try:
            ordered_targets = list(personal_streak._spread_targets(account))
        except Exception:
            ordered_targets = list(account.get('targets') or [])
        items = []
        for target in ordered_targets:
            key, entry = bmap.get(target, ('', {}))
            stamp = ''
            try:
                stamp = binding_stamp(account, target) if ref else ''
            except Exception:
                stamp = ''
            bucket = None
            try:
                bucket = tasks.manual_send_bucket(account, target, local) if ref in zones else None
            except Exception:
                bucket = None
            reason = ''
            if key in ('confirmed', 'receipt_only', 'page_echo', 'unconfirmed') or bucket == 'review':
                reason = '今日已处理或需先核对'
            elif not account.get('enabled', True):
                reason = '账号已停用'
            elif running:
                reason = '任务运行中'
            elif not stamp:
                reason = '需先绑定身份'
            elif paused or row.get('account_paused'):
                reason = '发送已暂停'
            elif ref not in zones:
                reason = '计划或模板未就绪'
            elif not key or bucket not in ('failed', 'unsent'):
                reason = '已处理或暂不可发送'
            time_text = entry.get('displaySentAt') or entry.get('displayLastAttemptAt') or ''
            label = dict(confirmed='已确认', receipt_only='已收回执', page_echo='仅回显', unconfirmed='待核验',
                         failed='发送失败', account_blocked='账号暂停', pending='待发送', unprocessed='待发送').get(key, '暂无记录')
            items.append(dict(
                target=target,
                label=label,
                reason=reason,
                confirmed=key == 'confirmed',
                pending=bucket == 'unsent',
                stamp=stamp,
                day=local.date().isoformat(),
                time=time_text,
                flameState=entry.get('flameState'),
                flameDays=entry.get('flameDays'),
                flameRecoverNeedDays=entry.get('flameRecoverNeedDays'),
                flameRecoverRemainingDays=entry.get('flameRecoverRemainingDays'),
                flameSource=entry.get('flameSource') or 'unavailable',
                flameStale=bool(entry.get('flameStale')),
            ))
        output.append(dict(name=account.get('username') or '未命名账号', ref=ref,
                           uid=account.get('unique_id') or '', generation=account.get('login_generation') or '',
                           items_list=items, count=sum(t['confirmed'] for t in items)))
    return output


def dashboard_view(accounts, snapshot, config, running, *, is_admin=False):
    snapshot = snapshot or {}
    config = config or {}
    unified = personal_streak.unified_schedule_enabled()
    base_rows = _safe_base_rows(accounts or [], snapshot, config, bool(running), unified)
    snap_rows = {r.get('account_ref'): r for r in (snapshot.get('accounts') or []) if r.get('account_ref')}
    summary = snapshot.get('summary') or {}
    pending_actionable = (
        summary.get('manual_unsent_targets')
        if summary.get('manual_unsent_targets') is not None and snapshot.get('unified', True)
        else (summary.get('today_pending_targets') or 0) + (summary.get('today_unprocessed_targets') or 0)
    )
    pending_actionable = pending_actionable or 0

    window = (config or {}).get('dailySendWindow') or {}
    start_h = int(window.get('startHour', 10) or 10)
    end_h = int(window.get('endHour', 18) or 18)
    interval_m = int(window.get('scheduleIntervalMinutes', 20) or 20)
    tz_name = getattr(tasks._schedule_timezone(config or {}), 'key', None) or 'Asia/Shanghai'
    try:
        now_local = datetime.now(ZoneInfo(tz_name))
    except Exception:
        now_local = datetime.now(ZoneInfo('Asia/Shanghai'))
    now_hm = now_local.strftime('%H:%M')
    start_min = start_h * 60
    span_min = max(30, end_h * 60 - start_min)
    now_min = now_local.hour * 60 + now_local.minute
    now_pct = max(0.0, min(100.0, (now_min - start_min) * 100.0 / span_min))
    ticks = []
    for frac in (0, 0.25, 0.5, 0.75, 1.0):
        m = int(round(start_min + span_min * frac))
        ticks.append({'pct': round(frac * 100, 2), 'label': f'{m // 60}:{m % 60:02d}'})

    risk_paused_refs = {
        a.get('account_ref') for a in (accounts or [])
        if isinstance(a, dict) and (streak_state.platform_risk_active(a, now_local) or streak_state.refusal_8101_active(a, now_local))
    }
    groups = []
    total_items = 0
    lit_items = 0
    first_key = ''
    for brow in base_rows:
        ref = brow.get('ref') or ''
        srow = snap_rows.get(ref) or {}
        bmap = _bucket_map(srow)
        items = []
        for idx, it in enumerate(brow.get('items_list') or []):
            key, entry = bmap.get(it.get('target'), ('', {}))
            cat = entry.get('categoryLabel') or ''
            if key == 'confirmed':
                send_label, send_cls = '已发送', 'ok'
            elif key == 'receipt_only':
                send_label, send_cls = '已收回执', 'warn'
            elif key == 'failed':
                send_label, send_cls = '发送失败', 'bad'
            elif key in ('page_echo', 'unconfirmed'):
                send_label, send_cls = '待确认', 'neutral'
            elif key == 'account_blocked':
                send_label, send_cls = '未发送', 'warn'
            else:
                send_label, send_cls = '未发送', 'neutral'
            flame_state = it.get('flameState')
            flame_days = it.get('flameDays')
            recover_remaining = it.get('flameRecoverRemainingDays')
            flame_stale = bool(it.get('flameStale'))
            flame_sub = flame_sub_text(flame_state, flame_days, recover_remaining, key, flame_stale)
            terminal_refusal = entry.get('category') in {
                'send_rejected', 'protocol_check_message_not_pass',
                'protocol_check_message_self_visible', 'protocol_user_blocked',
                'protocol_user_not_in_conversation', 'protocol_check_conversation_not_pass',
            }
            is_risk_paused = ref in risk_paused_refs
            can_retry = (
                key in ('failed', 'pending', 'unprocessed')
                and not srow.get('account_paused')
                and not terminal_refusal
            )
            if is_risk_paused and not running and key in ('failed', 'pending', 'unprocessed', 'account_blocked') and it.get('stamp'):
                can_retry = True
            if not unified or not it.get('stamp'):
                can_retry = False
            item_key = f'{ref or brow.get("uid") or "a"}-{idx}'
            if not first_key:
                first_key = item_key
            lit = flame_state == 1
            total_items += 1
            if key == 'confirmed':
                lit_items += 1
            reason_detail = _full_reason(key, entry, can_retry)
            confirm_text = (
                f'使用「{brow.get("name") or "账号"}」（账号尾号 {str(brow.get("uid") or "")[-4:]}）的当前模板，'
                f'仅向「{clean_display_name(it.get("target"))}」发送一次。'
            )
            if it.get('pending'):
                confirm_text += '这会提前执行今天的发送。'
            if is_risk_paused and can_retry:
                confirm_text += '注意：该账号当前处于风控暂停中，本次为人工手动发送，平台仍可能拒收。'
            items.append(dict(
                itemKey=item_key,
                target=it.get('target') or '',
                time=it.get('time') or '',
                label=it.get('label') or '暂无记录',
                sub=flame_sub,
                reasonFull=reason_detail,
                sentMessage=sent_message_text(key, entry),
                sendLabel=send_label,
                sendCls=send_cls,
                lit=lit,
                canRetry=can_retry,
                stamp=it.get('stamp') or '',
                day=it.get('day') or '',
                accountRef=ref,
                accountName=brow.get('name') or '',
                uid=brow.get('uid') or '',
                uidTail=str(brow.get('uid') or '')[-4:],
                generation=brow.get('generation') or '',
                confirmText=confirm_text,
                techLabel=it.get('label') or '',
                flameState=flame_state,
                flameDays=flame_days,
                flameRecoverNeedDays=it.get('flameRecoverNeedDays'),
                flameRecoverRemainingDays=recover_remaining,
                flameSource=it.get('flameSource') or 'unavailable',
                flameStale=flame_stale,
            ))
        groups.append(dict(
            ref=ref,
            name=brow.get('name') or '未命名账号',
            count=brow.get('count') or 0,
            total=len(items),
            targetRows=items,
        ))

    sum_total = summary.get('total_targets') or 0
    sum_done = summary.get('today_confirmed_targets') or 0
    sum_attention = summary.get('today_attention_targets') or 0
    enabled_accounts = snapshot.get('accounts') or []
    enabled_count = sum(1 for a in enabled_accounts if a.get('enabled') is not False)
    if not enabled_count:
        enabled_count = len(enabled_accounts)

    try:
        runnable_unsent = 0
        for acc in (accounts or []):
            if not isinstance(acc, dict) or not acc.get('enabled', True):
                continue
            for t in (acc.get('targets') or []):
                if tasks.manual_send_bucket(acc, t, now_local) == 'unsent':
                    runnable_unsent += 1
        pending_actionable = runnable_unsent
    except Exception:
        pass

    return dict(
        groups=groups,
        firstKey=first_key,
        total=sum_total or total_items,
        done=sum_done if sum_total else lit_items,
        attention=sum_attention,
        summaryTotal=sum_total,
        enabledCount=enabled_count or len(groups),
        pendingActionable=pending_actionable,
        unified=unified,
        singleSendNotice='' if unified else single_send_disabled_message(is_admin),
        windowText=f'{start_h}:00 – {end_h}:00',
        intervalText=f'每 {interval_m} 分钟',
        windowEnabled=bool(window.get('enabled', True)),
        nowLabel=now_hm,
        nowPct=round(now_pct, 2),
        ticks=ticks,
        accountCards=[
            {
                'ref': r.get('account_ref') or '',
                'username': r.get('username') or '未命名账号',
                'total': r.get('total_targets') or 0,
                'confirmed': len(r.get('confirmed_targets') or []),
                'state': r.get('state') or '',
                'attention': r.get('attention_count') or 0,
            }
            for r in enabled_accounts
        ],
    )
