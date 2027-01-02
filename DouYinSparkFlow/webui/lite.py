"""Display-only projections for the compact console. Never dispatch here."""
from datetime import datetime, timezone
from hashlib import sha256
import json

from core import personal_streak, streak_state, tasks, send_pause, unified_schedule


def binding_stamp(account, target):
    kind, _ = tasks.parse_chat_target(target)
    if kind == 'group':
        peer = tasks.get_bound_group_conversation_id(account, target)
    else:
        peer = streak_state.target_uid_binding(account, target).get('uid')
    if not peer or not account.get('account_ref'):
        return ''
    fields = [account['account_ref'], account.get('login_generation'), kind, target, str(peer)]
    return sha256(json.dumps(fields, ensure_ascii=False).encode()).hexdigest()


def plan_labels(principal):
    result = {}
    global_items = []
    try:
        from utils.config import get_config
        cfg = get_config(force_reload=True) or {}
        raw_vars = (cfg.get('sendStrategy') or {}).get('messageVariants') or []
        global_raw = [m.strip() for m in raw_vars if isinstance(m, str) and m.strip()]
        if not global_raw:
            mt = str(cfg.get('messageTemplate') or '').strip()
            if mt:
                global_raw = [line.strip() for line in mt.splitlines() if line.strip()]
        global_items = _message_preview_items(global_raw)
    except Exception:
        global_items = []
    try:
        for opt in personal_streak.account_options(principal):
            ref = opt['account_ref']
            plan = personal_streak.preferences(principal, ref)
            messages = plan.get('messages') or []
            custom_items = _message_preview_items(messages)
            is_custom = bool(custom_items)
            items = custom_items if is_custom else global_items
            result[ref] = dict(window=f"{plan['time']} – {plan['end_time']}",
                               active=plan['enabled'] and plan.get('global_window_enabled', True),
                               template=f'自定义 · {len(messages)} 条' if messages else '全局默认',
                               mode='custom' if is_custom else 'global',
                               sourceLabel='自定义文案' if is_custom else '跟随全局默认',
                               customCount=len(custom_items),
                               displayCount=len(items),
                               previewItems=items)
    except ValueError:
        return {}
    return result


def _message_preview_items(messages):
    items = []
    for raw in messages or []:
        text = str(raw or '').strip()
        if not text:
            continue
        tag = ''
        display = text
        prefix, suffix = '[互动表情:', ']'
        if text.startswith(prefix) and text.endswith(suffix):
            inner = text[len(prefix):-1].strip()
            tag = '互动表情'
            display = inner or text
        icon = ''
        if tag:
            icon = 'flame' if '火花' in display else 'sparkles'
        items.append({'text': display, 'tag': tag, 'raw': text, 'icon': icon})
    return items


def single_send_disabled_message(is_admin):
    if is_admin:
        return "单独发送需要统一调度。请在 .env 设置 SPARKFLOW_UNIFIED_SCHEDULE=1，并重新创建 Web 和调度器容器。"
    return "单独发送需要统一调度，请联系管理员开启。"


def records(accounts, snapshot, config, running, *, is_admin=False):
    now = datetime.now(timezone.utc)
    unified = personal_streak.unified_schedule_enabled()
    groups = personal_streak.account_groups(config, accounts, manual=True) if unified else []
    zones = {item['account_ref']: tasks._schedule_timezone(cfg) for cfg, rows in groups for item in rows}
    paused = config.get('protocolDryRun') or send_pause.should_pause_sending(now=now)
    rows = {r['account_ref']: r for r in snapshot['accounts']}
    output = []
    for account in accounts:
        ref = account['account_ref']
        row = rows.get(ref, {})
        local = now.astimezone(zones.get(ref) or tasks._schedule_timezone(config))
        states = {}
        for key, label in [('pending','待发送'),('unprocessed','待发送'),('failed','发送失败'),
                           ('account_blocked','账号暂停'),('unconfirmed','待核验'),('page_echo','待核验'),
                           ('receipt_only','已收回执'),('confirmed','已确认')]:
            for entry in row.get(key + '_targets', []):
                states[entry['target']] = (key, label, entry)
        items = []
        for target in personal_streak._spread_targets(account):
            key, label, entry = states.get(target, ('', '暂无记录', {}))
            stamp = binding_stamp(account, target)
            bucket = tasks.manual_send_bucket(account, target, local) if ref in zones else None
            reason = ''
            if key in ('confirmed','receipt_only','page_echo','unconfirmed') or bucket == 'review':
                reason = '今日已确认' if key == 'confirmed' else '请先核对记录，避免重复发送'
            elif not account.get('enabled', True):
                reason = '账号已停用'
            elif running:
                reason = '任务运行中'
            elif not stamp:
                reason = '需先绑定身份'
            elif not unified:
                reason = single_send_disabled_message(is_admin)
            elif paused or row.get('account_paused') or unified_schedule._account_block(account, local.date(), local):
                reason = '发送已暂停'
            elif ref not in zones:
                reason = '请检查账号计划与模板'
            elif not key or bucket not in ('failed','unsent'):
                reason = '已处理或暂不可发送'
            items.append(dict(target=target, label=label, reason=reason, confirmed=key=='confirmed',
                              pending=bucket=='unsent', stamp=stamp, day=local.date().isoformat(),
                              time=entry.get('displaySentAt') or entry.get('displayLastAttemptAt') or ''))
        output.append(dict(name=account.get('username') or '未命名账号', ref=ref,
                           uid=account['unique_id'], generation=account.get('login_generation') or '',
                           items_list=items, count=sum(t['confirmed'] for t in items)))
    return output
