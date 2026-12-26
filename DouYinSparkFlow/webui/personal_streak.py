"""Self-service sending preferences; the form cannot name another user."""

import asyncio
import os
from datetime import datetime
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from fastapi import Request
from fastapi.responses import JSONResponse, RedirectResponse

from core import personal_streak
from utils.config import get_config
from webui.users import _web_users_lock, ensure_account_refs


def _unified_schedule_enabled():
    return os.getenv('SPARKFLOW_UNIFIED_SCHEDULE') == '1'


def schedule_for(principal):
    try:
        options = personal_streak.account_options(principal)
        if _unified_schedule_enabled():
            # The old scheduler's next_run_at is not a prediction for the
            # unified scheduler. Don't fall through to a host cron time either.
            enabled = False
            for option in options:
                if not option['enabled']:
                    continue
                profile = personal_streak.preferences(principal, option['account_ref'])
                if profile.get('enabled') and profile.get('global_window_enabled', True):
                    enabled = True
                    break
            return {'personal': True, 'enabled': enabled, 'label': '按账号时段分散发送',
                    'nextTriggerAt': '', 'nextTriggerDisplay': '暂无预计发送时间', 'hasWorkNextTrigger': False}
        selected = [option for option in options if option['source'] in ('account', 'inherited')]
        if len(options) > 1 and any(option['source'] == 'account' for option in selected):
            rows = [personal_streak.preferences(principal, option['account_ref']) for option in selected if option['enabled']]
            due = sorted(str(row['next_run_at']) for row in rows if row.get('enabled') and row.get('next_run_at'))
            display = datetime.fromisoformat(due[0]).astimezone(ZoneInfo('Asia/Shanghai')).strftime('%m-%d %H:%M') if due else ''
            return {'personal': True, 'enabled': bool(due), 'label': '按账号设置续火花',
                    'nextTriggerAt': due[0] if due else '',
                    'nextTriggerDisplay': display + '（北京时间）' if display else '请查看各账号计划',
                    'hasWorkNextTrigger': bool(due)}
        profile = (personal_streak.preferences(principal, selected[0]['account_ref']) if selected
                   else personal_streak.preferences(principal))
        account_enabled = not selected or any(option['enabled'] for option in selected)
    except ValueError:
        return None
    # Empty messages with a revision are an explicit choice to inherit global
    # templates.  Old saved literal profiles may predate revisions, so retain
    # their existing overview card too.
    if not (profile.get("revision") or profile.get("messages")):
        return None
    enabled = account_enabled and bool(profile.get('enabled'))
    timestamp = profile.get("next_run_at") if enabled else ""
    display = datetime.fromisoformat(timestamp).astimezone(ZoneInfo(profile["timezone"])).strftime("%m-%d %H:%M") if timestamp else ""
    return {
        "personal": True, "enabled": enabled, "label": f"每天 {profile['time']}–{profile['end_time']} · {profile['timezone']}",
        "nextTriggerAt": timestamp or "", "nextTriggerDisplay": display or "自动发送已暂停", "hasWorkNextTrigger": enabled,
    }


def register_routes(app, *, principal, csrf_valid, render, flash):
    def with_current_session(request, expected, operation):
        with _web_users_lock():
            live = principal(request)
            if not live or any(live.get(key) != expected.get(key) for key in ("username", "role", "session_id")):
                raise PermissionError("登录状态已变化，请重新登录后核对设置。")
            return operation(live)

    def context(profile, options=(), chosen=None):
        unified_schedule = _unified_schedule_enabled()
        display = ""
        if not unified_schedule and profile.get("next_run_at"):
            display = datetime.fromisoformat(profile["next_run_at"]).astimezone(ZoneInfo(profile["timezone"])).strftime("%Y-%m-%d %H:%M")
        return {"preferences": profile, "next_personal_run": display, 'unified_schedule': unified_schedule,
                'inherited_window': profile if unified_schedule and profile.get('schedule_mode') == 'inherit' else None,
                'personal_accounts': options, 'selected_account': chosen}

    def for_page(live, requested=None, fallback=None):
        # Direct visits need the same stable refs as the account management page.
        ensure_account_refs()
        options = personal_streak.account_options(live)
        selected = next((item for item in options if item['account_ref'] == (requested or fallback)), None)
        if requested and selected is None:
            raise ValueError('该抖音账号不在你的个人计划范围内')
        if selected is None and options:
            selected = options[0]
        profile = (personal_streak.preferences(live, selected['account_ref']) if selected
                   else personal_streak.preferences(live))
        data = context(profile, options, selected)
        data['library'] = get_config(force_reload=True).get('sharedTemplates', [])
        return data

    @app.get("/preferences/streak")
    async def page(request: Request):
        current = principal(request)
        if not current:
            return RedirectResponse("/login", status_code=303)
        try:
            data = await asyncio.to_thread(with_current_session, request, current, lambda live: for_page(
                live, request.query_params.get('account_ref'), request.session.get('setup_account_ref')))
        except PermissionError:
            return RedirectResponse("/login", status_code=303)
        except ValueError:
            flash(request, '该抖音账号不在你的个人计划范围内。', 'warning')
            return RedirectResponse('/preferences/streak', status_code=303)
        return render(request, "personal_streak.html", {**data, "flash": request.session.pop("flash", None)})

    @app.post("/preferences/streak")
    async def save(request: Request):
        current = principal(request)
        if not current:
            return RedirectResponse("/login", status_code=303)
        form = await request.form()
        if not csrf_valid(request, str(form.get("csrf_token", ""))):
            return JSONResponse({"error": "页面已更新，请刷新后重试"}, status_code=403)
        asynchronous = request.headers.get("x-requested-with") == "XMLHttpRequest"
        messages = [line.strip() for line in str(form.get("messages", "")).splitlines() if line.strip()]
        entered_end = "24:00" if form.get("end_midnight") == "on" else form.get("end_time")
        ref = str(form.get('account_ref', '')) if 'account_ref' in form else None
        template_mode = str(form.get('template_mode', '')) if 'template_mode' in form else None
        send_mode = str(form.get('send_mode', '')) if 'send_mode' in form else None
        unified_schedule = _unified_schedule_enabled()
        schedule_mode = str(form.get('schedule_mode', '')) if unified_schedule and 'schedule_mode' in form else None
        fields = ('account_ref', 'edit_revision', 'template_mode', 'send_mode')
        if unified_schedule:
            fields += ('schedule_mode',)
        try:
            if any(len(form.getlist(name)) > 1 for name in fields):
                raise ValueError('提交的账号或设置存在重复字段，请刷新页面重试。')
            if ("edit_revision" not in form
                    or (ref is None and (unified_schedule or template_mode is not None or send_mode is not None))
                    or (unified_schedule and schedule_mode is None)):
                raise personal_streak.PreferenceConflict("页面版本已更新。输入已保留，请先重新打开设置页核对。")
            if unified_schedule and schedule_mode not in ('inherit', 'custom'):
                raise ValueError('请选择有效的账号发送时段来源。')
            # Core resolves the effective global window for inherited plans.
            # Values from the form only apply to custom windows.
            at_time = str(form.get('time', ''))
            timezone_name = str(form.get('timezone', ''))
            end_time = entered_end
            if schedule_mode == 'inherit':
                at_time, end_time, timezone_name = '00:00', '24:00', 'Asia/Shanghai'
            elif schedule_mode == 'custom' and not end_time:
                raise ValueError('请选择有效的结束时间。')
            saved = await asyncio.to_thread(with_current_session, request, current, lambda live: personal_streak.save_preferences(
                live, enabled=form.get("enabled") == "on",
                at_time=at_time, end_time=end_time, timezone_name=timezone_name, messages=messages,
                account_ref=ref, template_mode=template_mode, send_mode='spread' if unified_schedule else send_mode,
                expected_revision=str(form.get("edit_revision", "")),
                **({'schedule_mode': schedule_mode} if unified_schedule else {}),
            ))
        except PermissionError as exc:
            if asynchronous:
                return JSONResponse({"ok": False, "error": str(exc)}, status_code=401)
            return RedirectResponse("/login", status_code=303)
        except ValueError as exc:
            if asynchronous:
                return JSONResponse({"ok": False, "error": str(exc), "category": "edit_conflict" if isinstance(exc, personal_streak.PreferenceConflict) else "validation"}, status_code=409 if isinstance(exc, personal_streak.PreferenceConflict) else 400)
            try:
                data = await asyncio.to_thread(with_current_session, request, current, lambda live: for_page(live, ref))
            except PermissionError:
                return RedirectResponse('/login', status_code=303)
            except ValueError:
                flash(request, str(exc), 'warning')
                return RedirectResponse('/preferences/streak', status_code=303)
            entered = {**data['preferences'], 'next_run_at': '', 'enabled': form.get('enabled') == 'on',
                       'time': str(form.get('time', ''))[:5], 'end_time': str(entered_end or '24:00')[:5],
                       'timezone': str(form.get('timezone', ''))[:64], 'messages': messages[:20],
                       'revision': str(form.get('edit_revision', '')), 'send_mode': send_mode or 'at_start',
                       'template_mode': template_mode or ('custom' if messages else 'global')}
            if unified_schedule:
                if schedule_mode in ('inherit', 'custom'):
                    entered['schedule_mode'] = schedule_mode
                # Inherited inputs aren't submitted by the enhanced form and
                # must not be displayed as if they were the global window.
                for key in ('time', 'end_time', 'timezone'):
                    if schedule_mode == 'inherit' or (key not in form and not (key == 'end_time' and 'end_midnight' in form)):
                        entered[key] = data['preferences'].get(key)
            return render(request, "personal_streak.html", {**data, 'preferences': entered, 'next_personal_run': '',
                          "flash": {"message": str(exc), "level": "error"},
                          "edit_conflict": isinstance(exc, personal_streak.PreferenceConflict), "unsaved_input": True},
                          status_code=409 if isinstance(exc, personal_streak.PreferenceConflict) else 400)
        if asynchronous:
            return JSONResponse({"ok": True, "message": "你的续火花设置已保存。", "edit_revision": saved.get("revision", ""), "next_run_display": context(saved)["next_personal_run"], "automatic_enabled": bool(saved.get("enabled"))})
        flash(request, "你的续火花设置已保存。", "success")
        destination = '/preferences/streak' + ('?' + urlencode({'account_ref': ref}) if ref else '')
        return RedirectResponse(destination, status_code=303)
