"""Personal sending preferences and durable daily dispatch claims."""

from copy import deepcopy
from datetime import date, datetime, timedelta, timezone
import hashlib
import os
import re
import uuid
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from core import interactive_emoji
from core.msg_builder import FESTIVAL_WINDOW_END, FESTIVAL_WINDOW_START
from utils.config import get_config, get_userData


STORE_KEY = "personal_streak"
ACCOUNT_STORE_KEY = "personal_streak_accounts"  # account_ref -> owner -> plan
UTC = timezone.utc
MAX_START_FAILURE_RETRIES = 3
PRE_SEND_RECHECK_MINUTES = 10
END_TIME_RE = re.compile(r"(?:(?:[01]\d|2[0-3]):[0-5]\d|24:00)")


class PreferenceConflict(ValueError):
    pass


def _now():
    return datetime.now(UTC)


def _users():
    from webui import users
    return users


def _people():
    users = _users()
    people = {"admin": {"username": "", "enabled": True, "account_refs": []}}
    for user in users.get_web_users():
        people[users.stable_user_id(user)] = user
    return people


def _owners(accounts, people):
    owners = {}
    for key, person in people.items():
        if key == "admin":
            continue
        for ref in person.get("account_refs") or []:
            owners[ref] = key if ref not in owners else "!conflict"
    return {str(a.get("account_ref") or ""): owners.get(str(a.get("account_ref") or ""), "admin") for a in accounts}


def _legacy_global_refs(raw):
    """Read only explicit legacy account mappings from the Web-user store."""
    mappings = raw.get("legacy_global_schedule") or {}
    if not isinstance(mappings, dict):
        return {}
    result = {}
    for key, value in mappings.items():
        if not isinstance(value, dict):
            continue
        refs = value.get("account_refs")
        if not isinstance(refs, (list, tuple)):
            continue
        result[str(key)] = {str(ref) for ref in refs if str(ref)}
    return result


def _principal_key(principal, people):
    if not principal:
        raise ValueError("请先登录")
    if principal.get("role") == "admin":
        return "admin"
    wanted = str(principal.get("username") or "").casefold()
    for key, person in people.items():
        if key != "admin" and str(person.get("username") or "").casefold() == wanted and person.get("enabled") and not person.get("registration_pending"):
            return key
    raise ValueError("当前账号不可用")


def next_run(profile, now=None):
    now = (now or _now()).astimezone(UTC)
    zone = ZoneInfo(profile["timezone"])
    local = now.astimezone(zone)
    hour, minute = map(int, profile["time"].split(":"))
    candidate = local.replace(hour=hour, minute=minute, second=0, microsecond=0, fold=0)
    if candidate.astimezone(UTC) <= now:
        candidate = candidate + timedelta(days=1)
    # Round-trip normalizes a nonexistent local time during a DST transition.
    return candidate.astimezone(UTC)


def _end_minutes(value):
    text = str(value or "24:00")
    if not END_TIME_RE.fullmatch(text):
        raise ValueError("请选择有效的结束时间")
    if text == "24:00":
        return 24 * 60
    hour, minute = map(int, text.split(":"))
    return hour * 60 + minute


def _profile_end_time(profile):
    """Return the safe all-day default for data saved before end_time existed."""
    try:
        value = str((profile or {}).get("end_time") or "24:00")
        _end_minutes(value)
        return value
    except ValueError:
        return "24:00"


def _within_end_time(profile, now, *, due=None, claim=None):
    zone = ZoneInfo(profile["timezone"])
    local = now.astimezone(zone)
    if due is not None and due.astimezone(zone).date() != local.date():
        return False
    claim_date = str((claim or {}).get("local_date") or "")
    if claim_date and claim_date != local.date().isoformat():
        return False
    minute = local.hour * 60 + local.minute
    start = _end_minutes(profile['time']) if profile.get('send_mode') else 0
    return start <= minute < _end_minutes(_profile_end_time(profile))


def _default():
    return {"enabled": False, "time": "18:00", "end_time": "24:00", "timezone": str(os.getenv("TZ") or "Asia/Shanghai"), "messages": [], "next_run_at": ""}


def has_global_message_templates(config):
    """Whether the current message-builder path has a configured source.

    This deliberately does not use ``build_message_candidates``: that helper
    supplies its historical "续火花" fallback, which personal inheritance must
    never turn into a send.  Its branch order mirrors the builder instead.
    """
    if not isinstance(config, dict):
        return False
    holiday = config.get("happyNewYear") or {}
    if (holiday.get("enabled") and FESTIVAL_WINDOW_START <= date.today() <= FESTIVAL_WINDOW_END):
        return bool(str(holiday.get("messageTemplate") or "").strip())
    strategy = config.get("sendStrategy") or {}
    variants = strategy.get("messageVariants") or []
    return any(str(item).strip() for item in variants) or bool(str(config.get("messageTemplate") or "").strip())


def _account_plan(raw, key, ref):
    return ((raw.get(ACCOUNT_STORE_KEY) or {}).get(ref) or {}).get(key)


def _effective_plan(raw, key, ref):
    account = _account_plan(raw, key, ref) if ref else None
    legacy = (raw.get(STORE_KEY) or {}).get(key)
    if account is not None:
        return account, 'account'
    if legacy is not None:
        return legacy, 'inherited'
    if key == 'admin' or ref in _legacy_global_refs(raw).get(key, set()):
        return None, 'global'
    return None, 'unset'


def _account_options(raw, key, accounts, owners):
    result = []
    for account in accounts:
        ref = str(account.get('account_ref') or '')
        if not ref or owners.get(ref) != key:
            continue
        _, source = _effective_plan(raw, key, ref)
        result.append({'account_ref': ref, 'label': str(account.get('username') or '未命名账号'),
                       'source': source, 'enabled': bool(account.get('enabled', True)),
                       'has_targets': bool(account.get('targets') or account.get('group_targets'))})
    return result


def account_options(principal):
    users = _users()
    with users._web_users_lock():
        people = _people()
        key = _principal_key(principal, people)
        accounts = get_userData(force_reload=True)
        return _account_options(users._load_raw(), key, accounts, _owners(accounts, people))


def unified_schedule_enabled():
    return os.getenv('SPARKFLOW_UNIFIED_SCHEDULE') == '1'


def global_schedule(config):
    # Use the existing effective global defaults, not the old recovery clock.
    from core.tasks import _normalize_send_window, _schedule_timezone
    window = _normalize_send_window(config)
    return (window.get('spreadStart') or f"{window['startHour']:02d}:00",
            window['endTime'], str(_schedule_timezone(config)), window['enabled'])


def preferences(principal, account_ref=None):
    users = _users()
    with users._web_users_lock():
        people = _people()
        key = _principal_key(principal, people)
        raw = users._load_raw()
        if account_ref is not None:
            accounts = get_userData(force_reload=True)
            if not account_ref or _owners(accounts, people).get(account_ref) != key:
                raise ValueError('该抖音账号不在你的个人计划范围内')
            saved, source = _effective_plan(raw, key, account_ref)
        else:
            saved, source = (raw.get(STORE_KEY) or {}).get(key), 'inherited'
        profile = saved or _default()
        result = {field: deepcopy(profile.get(field)) for field in ("enabled", "time", "timezone", "messages", "next_run_at", "last_run")}
        result["end_time"] = _profile_end_time(profile)
        result["revision"] = str(profile.get("revision") or "")
        if account_ref is not None:
            result['source'] = source
            result['template_mode'] = 'custom' if profile.get('messages') else 'global'
            result['send_mode'] = profile.get('send_mode') or 'at_start'
            if unified_schedule_enabled():
                result['send_mode'] = 'spread'
                result['schedule_mode'] = profile.get('schedule_mode', 'custom') if saved else 'inherit'
                if result['schedule_mode'] == 'inherit':
                    start, end, zone, globally_enabled = global_schedule(get_config(force_reload=True))
                    result.update(time=start, end_time=end, timezone=zone, global_window_enabled=globally_enabled)
                result['enabled'] = bool(saved.get('enabled')) if saved is not None else True
                result['next_run_at'] = ''  # legacy batch estimate is not the unified planner
        return result


def save_preferences(principal, *, enabled, at_time, timezone_name, messages, end_time=None,
                     expected_revision=None, account_ref=None, template_mode=None, send_mode=None, schedule_mode=None):
    if schedule_mode not in (None, 'inherit', 'custom') or (schedule_mode is not None and account_ref is None):
        raise ValueError('请选择有效的账号时段来源')
    if schedule_mode == 'inherit':
        # Inherited values are resolved live by the planner, not copied from the form.
        at_time, end_time, timezone_name = '00:00', '24:00', 'Asia/Shanghai'
    if not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", str(at_time)):
        raise ValueError("请选择有效的续火花时间")
    try:
        ZoneInfo(str(timezone_name))
    except (ZoneInfoNotFoundError, ValueError, TypeError):
        raise ValueError("时区无效")
    if template_mode not in (None, 'global', 'custom') or send_mode not in (None, 'at_start', 'spread'):
        raise ValueError('请选择有效的发送方式与模板来源')
    if template_mode == 'global':
        messages = []
    if template_mode == 'custom' and not messages:
        raise ValueError('使用账号自定义模板时，请至少填写一条消息')
    if not isinstance(messages, list) or len(messages) > 20:
        raise ValueError("请填写 0–20 条消息，每行一条")
    messages = [str(message).strip() for message in messages]
    if any(not message or len(message) > 500 or "\x00" in message for message in messages):
        raise ValueError("每条消息应为 1–500 字")
    if account_ref is not None and any('[互动表情:' in message and not interactive_emoji.label_for(message)
                                       for message in messages):
        raise ValueError('互动表情请独占一行，只支持续火花、比心、在干嘛。')
    users = _users()
    with users._web_users_lock():
        people = _people()
        key = _principal_key(principal, people)
        accounts = get_userData(force_reload=True)
        owners = _owners(accounts, people)
        if account_ref is not None and (not account_ref or owners.get(account_ref) != key):
            raise ValueError('该抖音账号不在你的个人计划范围内')
        if enabled and not any(owner == key for owner in owners.values()):
            raise ValueError("请先添加或分配自己的抖音账号，再启用自动续火花")
        raw = users._load_raw()
        if account_ref is None:
            profiles = raw.setdefault(STORE_KEY, {})
            old = profiles.get(key) or {}
        else:
            profiles = raw.setdefault(ACCOUNT_STORE_KEY, {}).setdefault(account_ref, {})
            old = _effective_plan(raw, key, account_ref)[0] or {}
        selected_end_time = _profile_end_time(old) if end_time in (None, "") else str(end_time)
        end_minutes = _end_minutes(selected_end_time)
        start_hour, start_minute = map(int, str(at_time).split(":"))
        if end_minutes <= start_hour * 60 + start_minute:
            raise ValueError("结束时间必须晚于开始时间；暂不支持跨日")
        wanted = {"enabled": bool(enabled), "time": str(at_time), "end_time": selected_end_time, "timezone": str(timezone_name), "messages": messages}
        if expected_revision is not None and str(expected_revision) != str(old.get("revision") or ""):
            raise PreferenceConflict("设置已在另一页更新。你的输入已保留，请先核对已保存内容。")
        if not messages and (enabled or account_ref is None) and not has_global_message_templates(get_config(force_reload=True)):
            raise ValueError("个人消息留空时，请先在设置→消息中配置全局固定模板或变体")
        if account_ref is not None:
            wanted['send_mode'] = send_mode or 'at_start'
            if schedule_mode is not None:
                wanted['schedule_mode'] = schedule_mode
                wanted['send_mode'] = 'spread'
            elif old.get('schedule_mode'):
                wanted['schedule_mode'] = old['schedule_mode']
            if any(interactive_emoji.label_for(m) for m in messages):
                wanted['interactive_emoji'] = True
        if (account_ref is None or key in profiles) and ('interactive_emoji' in wanted or not old.get('interactive_emoji')) and all(
                (_profile_end_time(old) if field == "end_time" else old.get(field)) == value
                for field, value in wanted.items()):
            # Introducing the optional end-time control must not reset a legacy
            # plan's revision, pending claim or due time on an unchanged save.
            unchanged = deepcopy(old)
            unchanged["end_time"] = _profile_end_time(old)
            return unchanged
        wanted["revision"] = uuid.uuid4().hex
        # Editing mid-window does not trigger an extra run; new settings start
        # with the next daily opening. For spread, show the first actual slot.
        first = next_run(wanted) if enabled else None
        if first is not None and wanted.get('send_mode') == 'spread':
            account = next(a for a in accounts if a.get('account_ref') == account_ref)
            first = _first_spread_slot(wanted, account, first)
        wanted['next_run_at'] = first.isoformat(timespec='seconds') if first else ''
        if old.get("last_run"):
            wanted["last_run"] = deepcopy(old["last_run"])
        profiles[key] = wanted
        users._atomic_write_json(users.USERS_FILE, raw)
        return deepcopy(wanted)


def account_groups(config, accounts, *, manual=False, profile_key="", revision="", claim="", profile_account_ref=""):
    users = _users()
    with users._web_users_lock():
        people = _people()
        raw = users._load_raw()
        legacy_refs = _legacy_global_refs(raw)
        owners = _owners(accounts, people)
    # Preserve standalone installations and their existing sender behavior.
    if not profile_key and not (raw.get(STORE_KEY) or raw.get(ACCOUNT_STORE_KEY)) and len(people) == 1:
        return [(config, accounts)]
    groups = {}
    for account in accounts:
        ref = str(account.get("account_ref") or "")
        key = owners.get(ref, "admin")
        person = people.get(key)
        profile, source = _effective_plan(raw, key, ref)
        if source == 'account' and not profile.get('enabled') and not manual:
            continue
        legacy = (
            profile is None
            and bool(account.get("enabled", True))
            and ref in legacy_refs.get(key, set())
        )
        if not person or not person.get("enabled") or person.get("registration_pending"):
            continue
        if profile_key:
            pending = (profile or {}).get("claim") or {}
            if (key != profile_key or not profile or not profile.get('enabled')
                    or (source == 'account') != bool(profile_account_ref)
                    or (profile_account_ref and ref != profile_account_ref)
                    or profile.get('revision') != revision or pending.get('token') != claim):
                continue
        elif not manual and (key != "admin" or profile is not None) and not legacy:
            # Personal accounts are never swept up by the old global cron job.
            continue
        # An explicit saved empty personal message list inherits global text;
        # the verified Hangzhou legacy mapping still opts in existing accounts.
        if key != "admin" and not legacy and not ((profile or {}).get("messages") or (profile or {}).get("revision")):
            continue
        if profile is not None and not profile.get("messages") and not has_global_message_templates(config):
            continue
        group_key = (key, ref) if source == 'account' else key
        if group_key not in groups:
            effective = deepcopy(config)
            if profile and profile.get("messages"):
                effective["messageTemplate"] = profile["messages"][0]
                effective.setdefault("sendStrategy", {})["messageVariants"] = list(profile["messages"])
                effective["literalMessageTemplates"] = True
                effective['interactiveEmojiTemplates'] = source == 'account' and profile.get('interactive_emoji') is True
                effective.setdefault("happyNewYear", {})["enabled"] = False
            if profile:
                effective["scheduleTimezone"] = profile["timezone"]
                if unified_schedule_enabled() and manual and profile.get('schedule_mode') == 'inherit':
                    effective['scheduleTimezone'] = global_schedule(config)[2]
                hour = int(profile["time"].split(":")[0])
                end_time = _profile_end_time(profile)
                effective["dailySendWindow"] = {
                    "enabled": True,
                    "startHour": hour,
                    "endHour": _end_minutes(end_time) // 60,
                    "endTime": end_time,
                    "scheduleIntervalMinutes": 1,
                }
                if profile.get('send_mode') == 'spread':
                    effective['dailySendWindow']['spreadStart'] = profile['time']
                else:
                    effective['dailySendWindow']['exactTime'] = profile['time']
            groups[group_key] = (effective, [])
        scoped = dict(account)
        if profile_key and profile.get('send_mode') == 'spread':
            try:
                day = date.fromisoformat(pending['local_date'])
                scoped['targets'] = [target for target in _spread_targets(account)
                                     if spread_target_minute(
                                         account, target, profile['time'], _profile_end_time(profile), day
                                     ) in pending['spread_minutes']]
            except (KeyError, TypeError, ValueError):
                continue
        scoped["_personal_scope"] = {
            "owner": key,
            "revision": (profile or {}).get("revision", ""),
            "claim": claim if profile_key else "",
            # Captured from the encrypted preference profile, not account input.
            # Retry quota reads this provenance even when now is UTC.
            "schedule_timezone": (profile or {}).get("timezone", ""),
            "legacy_global_schedule": legacy,
            'admin_global_schedule': key == 'admin' and profile is None,
            'account_plan_ref': ref if source == 'account' else '',
        }
        groups[group_key][1].append(scoped)
    return list(groups.values())


def unified_accounts(config, accounts):
    """Return one effective plan per opted-in live account, never two schedules."""
    users = _users()
    with users._web_users_lock():
        people = _people()
        raw = users._load_raw()
        owners = _owners(accounts, people)
    global_start, global_end, global_zone, global_enabled = global_schedule(config)
    for account in accounts:
        ref = str(account.get('account_ref') or '')
        key = owners.get(ref)
        person = people.get(key) or {}
        if not ref or not account.get('enabled', True) or not person.get('enabled') or person.get('registration_pending'):
            continue
        profile, source = _effective_plan(raw, key, ref)
        if profile is not None and not profile.get('enabled'):
            continue
        profile = profile or {}
        if profile and profile.get('schedule_mode', 'custom') == 'custom':
            start, end, zone = profile['time'], _profile_end_time(profile), profile['timezone']
        elif global_enabled:
            start, end, zone = global_start, global_end, global_zone
        else:
            continue
        effective = deepcopy(config)
        if profile.get('messages'):
            effective['messageTemplate'] = profile['messages'][0]
            effective.setdefault('sendStrategy', {})['messageVariants'] = list(profile['messages'])
            effective['literalMessageTemplates'] = True
            effective['interactiveEmojiTemplates'] = source == 'account' and profile.get('interactive_emoji') is True
            effective.setdefault('happyNewYear', {})['enabled'] = False
        effective['scheduleTimezone'] = zone
        scope = {'owner': key, 'revision': profile.get('revision', ''), 'schedule_timezone': zone,
                 'account_plan_ref': ref if source == 'account' else '', 'unified_schedule': True}
        yield effective, dict(account, _personal_scope=scope), (start, end, zone)


def _scoped_plan(raw, account, scope):
    ref = str(account.get('account_ref') or '')
    profile, source = _effective_plan(raw, scope.get('owner'), ref)
    if (ref if source == 'account' else '') != (scope.get('account_plan_ref') or ''):
        return None, False
    return profile, True


def authorized(account):
    scope = account.get("_personal_scope")
    if not isinstance(scope, dict):
        return True
    from core.identity import account_login_generation, account_uid
    live = next((item for item in get_userData(force_reload=True)
                 if item.get("account_ref") == account.get("account_ref")), None)
    if not live or not live.get("enabled", True):
        return False
    if account_uid(live) != account_uid(account) or account_login_generation(live) != account_login_generation(account):
        return False
    users = _users()
    with users._web_users_lock():
        people = _people()
        owners = _owners([account], people)
        key = owners.get(str(account.get("account_ref") or ""))
        person = people.get(key) or {}
        if key != scope.get("owner") or not person.get("enabled") or person.get("registration_pending"):
            return False
        raw = users._load_raw()
        profile, source_matches = _scoped_plan(raw, account, scope)
        if not source_matches:
            return False
        if scope.get("legacy_global_schedule"):
            return profile is None and str(account.get("account_ref") or "") in _legacy_global_refs(raw).get(key, set())
        profile = profile or {}
        if profile.get("revision", "") != scope.get("revision", ""):
            return False
        if scope.get('unified_schedule') and (not unified_schedule_enabled() or (profile and not profile.get('enabled'))):
            return False
        pending = profile.get("claim") or {}
        if scope.get("claim") and (not profile.get("enabled") or pending.get("token") != scope["claim"] or float(pending.get("expires", 0)) <= _now().timestamp()):
            return False
    return True


def authorized_schedule_timezone(account):
    """Return the profile timezone only after the personal scope is live."""
    scope = account.get("_personal_scope")
    if not isinstance(scope, dict) or scope.get("legacy_global_schedule"):
        return None
    if not authorized(account):
        return None
    name = str(scope.get("schedule_timezone") or "").strip()
    if not name:
        return None
    users = _users()
    with users._web_users_lock():
        profile, source_matches = _scoped_plan(users._load_raw(), account, scope)
        if not source_matches:
            return None
        profile = profile or {}
        if str(profile.get("timezone") or "").strip() != name:
            return None
    try:
        return ZoneInfo(str(profile["timezone"]))
    except (ZoneInfoNotFoundError, ValueError, TypeError):
        return None


def protocol_send_deadline(account, now=None):
    """Return a claimed personal job's verified end boundary in epoch ms.

    The protocol child cannot read the encrypted web-user profile safely, so it
    receives only this checked, absolute deadline.  No deadline is supplied for
    manual or global work, preserving their existing no-claim behavior.
    """
    scope = account.get("_personal_scope") or {}
    if not isinstance(scope, dict) or not scope.get("claim"):
        return None
    now = (now or _now()).astimezone(UTC)
    # Revalidate the scope and token after any queueing before handing the
    # child a deadline.  Manual/global accounts have no claim and return above.
    if not authorized(account):
        return None
    users = _users()
    with users._web_users_lock():
        profile, source_matches = _scoped_plan(users._load_raw(), account, scope)
        if not source_matches:
            return None
        profile = profile or {}
        claim = profile.get("claim") or {}
        if (
            not profile
            or not profile.get("enabled")
            or profile.get("revision", "") != scope.get("revision", "")
            or claim.get("token") != scope.get("claim")
            or not _within_end_time(profile, now, claim=claim)
        ):
            return None
        try:
            claim_expires = float(claim["expires"])
        except (KeyError, TypeError, ValueError, OverflowError):
            return None
        if claim_expires <= now.timestamp():
            return None
        local = now.astimezone(ZoneInfo(profile["timezone"]))
        midnight = local.replace(hour=0, minute=0, second=0, microsecond=0)
        deadline = midnight + timedelta(minutes=_end_minutes(_profile_end_time(profile)))
        return min(
            int(deadline.astimezone(UTC).timestamp() * 1000),
            int(claim_expires * 1000),
        )


def within_send_window(account, now=None):
    """Apply the end-time gate only to claimed automatic personal jobs.

    Manual sends deliberately have no claim token and retain their existing
    bypass semantics.  The browser sender invokes this immediately before
    Enter, after any queueing or UI work that could cross the boundary.
    """
    scope = account.get("_personal_scope") or {}
    if not scope.get("claim"):
        return True
    now = (now or _now()).astimezone(UTC)
    users = _users()
    with users._web_users_lock():
        profile, source_matches = _scoped_plan(users._load_raw(), account, scope)
        if not source_matches:
            return False
        profile = profile or {}
        claim = profile.get("claim") or {}
        if (not profile or not profile.get('enabled') or profile.get('revision', '') != scope.get('revision', '')
                or claim.get("token") != scope.get("claim")):
            return False
        return _within_end_time(profile, now, claim=claim)


def spread_target_minute(account, target, start, end, local_day):
    """Stable, date-specific minute slots; crowded windows can have collisions."""
    start_minute, end_minute = _end_minutes(start), _end_minutes(end)
    width = end_minute - start_minute
    if width <= 0:
        raise ValueError('发送时段无效')
    seed = f"{local_day.isoformat()}|{account.get('account_ref', '')}|{target}"
    digest = hashlib.sha256(seed.encode('utf-8')).digest()
    return start_minute + int.from_bytes(digest[:8], 'big') % width


def _spread_targets(account):
    from core.tasks import _dedupe_group_target_aliases
    return _dedupe_group_target_aliases([t for t in account.get('targets') or [] if isinstance(t, str)])


def _spread_minutes(profile, account, day):
    return {spread_target_minute(account, target, profile['time'], _profile_end_time(profile), day)
            for target in _spread_targets(account)}


def _slot_at(local_day, minute):
    wall = local_day.replace(hour=minute // 60, minute=minute % 60, second=0, microsecond=0, fold=0)
    # Do not dispatch a nonexistent wall time or run twice on DST rollback.
    instant = wall.astimezone(UTC)
    return instant if instant.astimezone(local_day.tzinfo).replace(tzinfo=None) == wall.replace(tzinfo=None) else None


def _due_spread_minutes(profile, account, now, after):
    local = now.astimezone(ZoneInfo(profile['timezone']))
    return [minute for minute in sorted(_spread_minutes(profile, account, local.date()))
            if minute > after and (instant := _slot_at(local, minute)) is not None and instant <= now]


def _first_spread_slot(profile, account, opening):
    local = opening.astimezone(ZoneInfo(profile['timezone']))
    for minute in sorted(_spread_minutes(profile, account, local.date())):
        slot = _slot_at(local, minute)
        if slot is not None and slot >= opening and _within_end_time(profile, slot):
            return slot
    return opening


def _next_spread_run(profile, account, now, after_minute):
    zone = ZoneInfo(profile['timezone'])
    local = now.astimezone(zone)
    for minute in sorted(_spread_minutes(profile, account, local.date())):
        if minute <= after_minute:
            continue
        slot = _slot_at(local, minute)
        if slot is None:
            continue
        if slot > now and _within_end_time(profile, slot):
            return slot
        # If the preceding job ran across this slot, dispatch on next tick.
        if slot <= now and _within_end_time(profile, now):
            return now
    return _first_spread_slot(profile, account, next_run(profile, now))


def _job_profile(raw, job):
    if job.get('account_ref'):
        return _account_plan(raw, job['key'], job['account_ref'])
    return (raw.get(STORE_KEY) or {}).get(job['key'])


def claim_due(now=None):
    now = (now or _now()).astimezone(UTC)
    users = _users()
    with users._web_users_lock():
        people = _people()
        raw = users._load_raw()
        profiles = raw.get(STORE_KEY) or {}
        accounts = get_userData(force_reload=True)
        owners = _owners(accounts, people)
        by_ref = {a.get('account_ref'): a for a in accounts if a.get('enabled', True)}
        candidates = [(key, '', profile) for key, profile in profiles.items()
                      if any(owner == key and _account_plan(raw, key, ref) is None for ref, owner in owners.items())]
        candidates += [(key, ref, profile) for ref, plans in (raw.get(ACCOUNT_STORE_KEY) or {}).items()
                       for key, profile in plans.items() if owners.get(ref) == key and ref in by_ref]
        allowed_for_account_plan = None
        for key, ref, profile in sorted(candidates, key=lambda item: str(item[2].get('next_run_at') or '9999')):
            person = people.get(key) or {}
            if not profile.get("enabled") or not person.get("enabled") or person.get("registration_pending"):
                continue
            try:
                due = datetime.fromisoformat(profile["next_run_at"])
                claim = profile.get("claim") or {}
                if due > now or float(claim.get("expires", 0)) > now.timestamp():
                    continue
            except (KeyError, TypeError, ValueError):
                continue
            spreading = bool(ref and profile.get('send_mode') == 'spread')
            if not _within_end_time(profile, now, due=due):
                profile.pop('claim', None)
                if ref and claim:
                    profile['last_run'] = {'status': 'unknown', 'at': now.isoformat(timespec='seconds')}
                elif ref and (profile.get('last_run') or {}).get('status') == 'deferred_pre_send':
                    profile['last_run'] = {'status': 'window_closed_pre_send', 'at': now.isoformat(timespec='seconds')}
                opening = next_run(profile, now)
                if spreading:
                    opening = _first_spread_slot(profile, by_ref[ref], opening)
                profile['next_run_at'] = opening.isoformat(timespec='seconds')
                users._atomic_write_json(users.USERS_FILE, raw)
                continue
            if ref:
                # Preserve the existing host-wide sending guard. Don't spend a
                # due batch on a worker that would be blocked before launch.
                if allowed_for_account_plan is None:
                    from core.recovery_queue import allowed_now
                    from core.send_pause import should_pause_sending
                    allowed_for_account_plan = allowed_now(now) and not should_pause_sending(now=now)
                if not allowed_for_account_plan:
                    continue
            if ref and claim and not spreading:
                # The previous worker's outcome is uncertain; do not run the
                # same daily batch a second time on an expired lease.
                profile.pop('claim', None)
                profile['last_run'] = {'status': 'unknown', 'at': now.isoformat(timespec='seconds')}
                profile['next_run_at'] = next_run(profile, now).isoformat(timespec='seconds')
                users._atomic_write_json(users.USERS_FILE, raw)
                continue
            if spreading:
                zone = ZoneInfo(profile['timezone'])
                local = now.astimezone(zone)
                if claim and 'spread_through' in claim:
                    # An expired worker may already have pressed Enter. Treat
                    # its issued batch as unknown, not as eligible for retry.
                    profile.pop('claim', None)
                    profile['spread_cursor'] = {'day': claim['local_date'], 'minute': claim['spread_through']}
                    profile['last_run'] = {'status': 'unknown', 'at': now.isoformat(timespec='seconds')}
                    profile['next_run_at'] = _next_spread_run(
                        profile, by_ref[ref], now, claim['spread_through']
                    ).isoformat(timespec='seconds')
                    users._atomic_write_json(users.USERS_FILE, raw)
                    continue
                cursor = profile.get('spread_cursor') or {}
                after = cursor.get('minute', -1) if cursor.get('day') == local.date().isoformat() else -1
                due_minutes = _due_spread_minutes(profile, by_ref[ref], now, after)
                if not due_minutes:
                    profile['next_run_at'] = _next_spread_run(profile, by_ref[ref], now, after).isoformat(timespec='seconds')
                    users._atomic_write_json(users.USERS_FILE, raw)
                    continue
            token = uuid.uuid4().hex
            profile["claim"] = {
                "token": token,
                "expires": now.timestamp() + 1800,
                "local_date": now.astimezone(ZoneInfo(profile["timezone"])).date().isoformat(),
            }
            job = {'key': key, 'revision': profile['revision'], 'token': token}
            if ref:
                job['account_ref'] = ref
            if spreading:
                # Issue a bounded slot batch. The sender uses it even if it starts late.
                profile['claim'].update(spread_through=max(due_minutes), spread_minutes=due_minutes)
            users._atomic_write_json(users.USERS_FILE, raw)
            return job
    return None


def finish_claim(job, *, busy=False, outcome="success", now=None):
    """Record a claimed job's outcome without ever retrying an uncertain send.

    ``failed`` is reserved for a Popen failure, before a child existed.  Only
    those failures receive a small, durable startup retry budget. A proven
    pre-send block preserves the slot; unknown or partial work never reopens
    the issued batch, even if no receipt could be collected.
    """
    now = (now or _now()).astimezone(UTC)
    users = _users()
    with users._web_users_lock():
        raw = users._load_raw()
        profile = _job_profile(raw, job)
        if not profile or profile.get("revision") != job["revision"] or (profile.get("claim") or {}).get("token") != job["token"]:
            return
        claim = profile.pop("claim", None) or {}
        retry_at = now + timedelta(minutes=1)
        can_retry = _within_end_time(profile, retry_at, claim=claim)
        if busy:
            profile["next_run_at"] = (retry_at if can_retry else next_run(profile, now)).isoformat(timespec="seconds")
        elif outcome == 'deferred_pre_send' and job.get('account_ref'):
            retry_at = now + timedelta(minutes=PRE_SEND_RECHECK_MINUTES)
            can_recheck = _within_end_time(profile, retry_at, claim=claim)
            profile['last_run'] = {'status': 'deferred_pre_send' if can_recheck else 'window_closed_pre_send',
                                   'at': now.isoformat(timespec='seconds')}
            future = retry_at if can_recheck else next_run(profile, now)
            if not can_recheck and profile.get('send_mode') == 'spread':
                live = next((a for a in get_userData(force_reload=True)
                             if a.get('account_ref') == job['account_ref']), None)
                if live:
                    future = _first_spread_slot(profile, live, future)
            profile['next_run_at'] = future.isoformat(timespec='seconds')
        elif outcome == "failed":
            failures = int(profile.get("start_failure_count") or 0) + 1
            retry_scheduled = failures < MAX_START_FAILURE_RETRIES and can_retry
            profile["last_run"] = {
                "status": "failed", "at": now.isoformat(timespec="seconds"),
                "retry_scheduled": retry_scheduled, "retry_count": failures,
            }
            if retry_scheduled:
                profile["start_failure_count"] = failures
                profile["next_run_at"] = retry_at.isoformat(timespec="seconds")
            else:
                profile.pop("start_failure_count", None)
                profile["next_run_at"] = next_run(profile, now).isoformat(timespec="seconds")
        else:
            profile.pop("start_failure_count", None)
            status = outcome if outcome in {'unknown', 'partial', 'no_dispatchable_targets'} else 'completed'
            profile["last_run"] = {"status": status, "at": now.isoformat(timespec="seconds")}
            future = next_run(profile, now)
            if 'spread_through' in claim:
                through = claim['spread_through']
                profile['spread_cursor'] = {'day': claim['local_date'], 'minute': through}
                ref = job.get('account_ref')
                live = next((a for a in get_userData(force_reload=True) if a.get('account_ref') == ref), None)
                if live and _within_end_time(profile, now, claim=claim):
                    future = _next_spread_run(profile, live, now, through)
            profile['next_run_at'] = future.isoformat(timespec='seconds')
        users._atomic_write_json(users.USERS_FILE, raw)


def renew_claim(job, now=None):
    now = (now or _now()).astimezone(UTC)
    users = _users()
    with users._web_users_lock():
        raw = users._load_raw()
        profile = _job_profile(raw, job) or {}
        pending = profile.get("claim") or {}
        if not profile.get("enabled") or profile.get("revision") != job["revision"] or pending.get("token") != job["token"]:
            return
        if float(pending.get("expires", 0)) < now.timestamp() + 1500:
            pending["expires"] = now.timestamp() + 1800
            users._atomic_write_json(users.USERS_FILE, raw)
