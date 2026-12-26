"""Lightweight background manual-task tracking and completion summaries."""
import json
import os
import time
from datetime import datetime
from pathlib import Path

from filelock import FileLock, Timeout as FileLockTimeout

from utils.config import repo_root


def _state_path():
    return Path(repo_root()) / 'logs' / 'manual-task-state.json'


def _today_report_path():
    try:
        from core import tasks
        tz = tasks._schedule_timezone()
        day = datetime.now(tz).date().isoformat()
    except Exception:
        day = datetime.now().date().isoformat()
    return Path(repo_root()) / 'logs' / 'run_reports' / f'{day}.jsonl'


def report_offset_today():
    try:
        p = _today_report_path()
        return p.stat().st_size if p.exists() else 0
    except OSError:
        return 0


def record_manual_start(pid, mode, report_offset, pre_confirmed=None):
    sp = _state_path()
    sp.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        'pid': int(pid),
        'mode': str(mode or 'manual'),
        'startedAt': time.time(),
        'reportOffset': int(report_offset or 0),
        'preConfirmed': pre_confirmed,
        'reported': False,
        'finishedAt': None,
        'summary': None,
    }
    with FileLock(str(sp) + '.lock', timeout=10):
        tmp = sp.with_name(sp.name + '.tmp')
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding='utf-8')
        os.replace(tmp, sp)


def _load_state():
    sp = _state_path()
    try:
        return json.loads(sp.read_text(encoding='utf-8')) if sp.exists() else None
    except Exception:
        return None


def _pid_running(pid):
    if not pid or int(pid) <= 0:
        return False
    pid = int(pid)
    try:
        stat_text = Path(f'/proc/{pid}/stat').read_text(encoding='utf-8')
        after = stat_text.rsplit(')', 1)[1].strip()
        return after.split()[0] != 'Z'
    except Exception:
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        except Exception:
            return False


def _read_new_entries(offset):
    p = _today_report_path()
    try:
        if not p.exists():
            return []
        size = p.stat().st_size
        start = max(0, int(offset or 0))
        if size < start:
            start = 0
        start = max(start, size - 4 * 1024 * 1024)
        with p.open('rb') as fh:
            fh.seek(start)
            raw = fh.read().decode('utf-8', errors='replace')
        out = []
        for line in raw.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
                if isinstance(obj, dict):
                    out.append(obj)
            except json.JSONDecodeError:
                continue
        return out
    except OSError:
        return []


def _build_summary(entries, pre_confirmed):
    # Last record per (runId, accountRef, targetRef) is the final outcome for that target in that run.
    latest = {}
    run_statuses = {}
    for e in entries:
        rid = e.get('runId') or ''
        key = (rid, e.get('accountRef') or '', e.get('targetRef') or '')
        latest[key] = e
        run_statuses[rid] = str(e.get('runStatus') or '')
    statuses = [str(v.get('status') or '') for v in latest.values()]
    attempted = sum(1 for s in statuses if s != 'not_sent_today')
    confirmed = sum(1 for s in statuses if s == 'send_confirmed')
    failed = sum(1 for s in statuses if s.startswith('failed'))
    other = max(0, attempted - confirmed - failed)
    skipped = (not entries) or (attempted == 0 and any(s.startswith('skipped_') for s in run_statuses.values()))

    if skipped:
        if any(s == 'skipped_no_runnable_accounts' for s in run_statuses.values()):
            text = '本次没有可执行的目标（目标已被处理，或账号处于风控/登录暂停）。'
        else:
            text = '本次任务被跳过，未执行发送。'
    elif attempted == 0:
        text = '任务已结束，没有目标进入实际发送。'
    else:
        text = f'本次尝试 {attempted} 个目标：确认送达 {confirmed} 个，失败 {failed} 个' + (f'，其他状态 {other} 个。' if other else '。')

    summary = {
        'attempted': attempted, 'confirmed': confirmed, 'failed': failed,
        'other': other, 'skipped': skipped, 'text': text, 'totalRuns': len(run_statuses),
    }
    try:
        from webui.ops import get_send_console_snapshot
        snap = get_send_console_snapshot()
        s = (snap or {}).get('summary') or {}
        summary['todayConfirmed'] = s.get('today_confirmed_targets')
        summary['todayTotal'] = s.get('total_targets')
        if pre_confirmed is not None and summary.get('todayConfirmed') is not None:
            summary['deltaConfirmed'] = summary['todayConfirmed'] - int(pre_confirmed)
    except Exception:
        pass
    return summary


def current_status():
    from webui.ops import task_run_lock_status, get_send_console_snapshot

    lock = task_run_lock_status()
    lock_running = bool(lock.get('running'))
    now = time.time()

    with FileLock(str(_state_path()) + '.lock', timeout=5):
        st = _load_state()
        age = int(lock.get('ageSeconds') or 0)
        pid_alive = False
        if st and st.get('pid'):
            try:
                pid_alive = _pid_running(int(st['pid']))
            except Exception:
                pid_alive = False
        started = float((st or {}).get('startedAt') or 0)
        manual_recent = bool(st) and (now - started < 900)
        manual_running = manual_recent and pid_alive
        running = lock_running or manual_running
        if not age and running and started:
            age = max(0, int(now - started))

        if st and not running and not st.get('reported'):
            entries = _read_new_entries(st.get('reportOffset'))
            summary = _build_summary(entries, st.get('preConfirmed'))
            if _load_state() and _load_state().get('pid') == st.get('pid'):
                st['reported'] = True
                st['finishedAt'] = now
                st['summary'] = summary
                sp = _state_path()
                tmp = sp.with_name(sp.name + '.tmp')
                tmp.write_text(json.dumps(st, ensure_ascii=False), encoding='utf-8')
                os.replace(tmp, sp)

    mode = (st or {}).get('mode') or ''
    label_map = {'unsent': '手动补发待发送', 'failed': '手动补发异常', 'all': '手动补发全部'}
    label = label_map.get(mode, '手动发送') if (st and (running and (manual_running or mode))) else ('后台自动发送' if running else '')
    if running and not manual_running and not lock_running:
        running = False

    out = {
        'running': bool(running),
        'ageSeconds': age if running else 0,
        'pid': (lock.get('pid') or (st or {}).get('pid')) if running else None,
        'label': label if running else '',
        'stateId': (f"{int(started)}:{st.get('pid')}" if st and st.get('startedAt') else ''),
        'finishedAt': (st or {}).get('finishedAt') if st and st.get('reported') else None,
        'summary': (st or {}).get('summary') if st and st.get('reported') else None,
    }
    # Expose current hero button runnable count so it stays in sync after runs.
    try:
        from core import tasks as core_tasks
        from utils.config import get_userData, get_config
        now_local = datetime.now(core_tasks._schedule_timezone(get_config(force_reload=True) or {}))
        accounts = [u for u in (get_userData(force_reload=True) or []) if isinstance(u, dict) and u.get('enabled', True)]
        unsent_count = 0
        for a in accounts:
            for t in (a.get('targets') or []):
                if core_tasks.manual_send_bucket(a, t, now_local) == 'unsent':
                    unsent_count += 1
        out['runnableUnsent'] = unsent_count
    except Exception:
        pass
    return out
