"""Read-only platform flame snapshot sync (never sends messages)."""
import json
import os
import shutil
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from filelock import FileLock, Timeout as FileLockTimeout

from core import streak_state
from utils.config import get_userData, repo_root, update_user_data
from utils.logger import setup_logger

logger = setup_logger()

_STATE_LOCK = threading.Lock()
_BG_RUNNING = False
_AUTO_SYNC_LOCK = threading.Lock()
_LAST_AUTO_SYNC_ATTEMPT = 0.0


def _local_tz():
    name = str(os.getenv("SPARKFLOW_TIMEZONE") or os.getenv("TZ") or "Asia/Shanghai").strip() or "Asia/Shanghai"
    try:
        return ZoneInfo(name)
    except Exception:
        return timezone(timedelta(hours=8), name="Asia/Shanghai")


def _flame_cache_local_date(account):
    raw = account.get("flame_cache_synced_at")
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(str(raw).strip().replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(_local_tz()).date()
    except Exception:
        return None


def missing_today_snapshot_refs(accounts, now=None):
    """Refs of enabled cookie accounts whose flame_cache was not synced today."""
    current = now or datetime.now(_local_tz())
    if current.tzinfo is None:
        current = current.replace(tzinfo=_local_tz())
    today = current.astimezone(_local_tz()).date()
    missing = []
    for acc in accounts or []:
        if not isinstance(acc, dict) or not acc.get("enabled", True) or not acc.get("cookies"):
            continue
        ref = acc.get("account_ref")
        if ref and _flame_cache_local_date(acc) != today:
            missing.append(ref)
    return missing


def maybe_auto_sync(accounts, min_interval_seconds=180, now=None):
    """Start one background sync when today's snapshot is missing; throttle repeats."""
    global _LAST_AUTO_SYNC_ATTEMPT
    missing = missing_today_snapshot_refs(accounts, now=now)
    if not missing:
        return {"needed": False, "started": False}
    if is_running():
        return {"needed": True, "running": True, "started": False}
    with _AUTO_SYNC_LOCK:
        now_mono = time.monotonic()
        if _LAST_AUTO_SYNC_ATTEMPT and now_mono - _LAST_AUTO_SYNC_ATTEMPT < min_interval_seconds:
            return {"needed": True, "cooldown": True, "started": False}
        started = schedule_background_sync(account_refs=missing, delay_seconds=1)
        if started:
            _LAST_AUTO_SYNC_ATTEMPT = now_mono
        return {"needed": True, "started": started, "running": started}


def _lock_path():
    p = Path(repo_root()) / "logs" / "flame-sync.lock"
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


def _seed_cache(account):
    """Nickname/identity seeds only (never carry old flameInfo into new fetch)."""
    seeds = {}
    for entry in account.get("protocol_targets_cache") or []:
        if not isinstance(entry, dict):
            continue
        sec = str(entry.get("secUid") or "").strip()
        peer = str(entry.get("peerUserId") or "").strip()
        if not sec and not peer:
            continue
        item = {"secUid": sec, "peerUserId": peer}
        if entry.get("nickname"):
            item["nickname"] = entry["nickname"]
        seeds[sec or peer] = item
    fi = account.get("friend_index") or {}
    if isinstance(fi, dict):
        for name, info in fi.items():
            if not isinstance(info, dict):
                continue
            sec = str(info.get("secUid") or "").strip()
            peer = str(info.get("peerUserId") or "").strip()
            label = str(info.get("visibleName") or name or "").strip()
            if not sec and not peer:
                continue
            key = sec or peer
            item = seeds.get(key) or {"secUid": sec, "peerUserId": peer}
            if not item.get("nickname") and label:
                item["nickname"] = label
            if sec:
                item["secUid"] = sec
            if peer:
                item["peerUserId"] = peer
            seeds[key] = item
    return list(seeds.values())


def _target_names_for_entry(account, entry):
    entry_refs = set(streak_state._refs_from_record(entry))
    nickname = streak_state.normalize_target_name(entry.get("nickname") or "").casefold()
    matched = []
    for target in account.get("targets") or []:
        tname = str(target or "").strip()
        if not tname or tname.startswith(("群聊：", "群聊:")):
            continue
        tref = streak_state.resolve_target_ref(account, tname)
        trefs = {tref} if tref else set()
        # Also collect peer/sec sibling refs from friend_index bindings.
        for info in (account.get("friend_index") or {}).values():
            if isinstance(info, dict):
                irefs = set(streak_state._refs_from_record({
                    "secUid": info.get("secUid"),
                    "peerUserId": info.get("peerUserId"),
                    "stableKeys": info.get("stableKeys"),
                }))
                if tref and tref in irefs:
                    trefs |= irefs
        if (trefs and entry_refs & trefs) or (nickname and nickname == streak_state.normalize_target_name(tname).casefold()):
            matched.append(tname)
    return matched


def _fetch_one_account(account, timeout_seconds=150):
    node_path = shutil.which("node") or "node"
    root = str(repo_root())
    payload = {
        "repoRoot": root,
        "cacheOnly": True,
        "account": {
            "username": account.get("username") or "",
            "cookies": account.get("cookies") or [],
            "protocol_targets_cache": _seed_cache(account),
        },
        "messagesByTarget": {},
    }
    proc = subprocess.run(
        [node_path, str(Path(root) / "core" / "protocol_sender.mjs")],
        input=json.dumps(payload, ensure_ascii=False),
        text=True,
        capture_output=True,
        cwd=root,
        check=False,
        timeout=timeout_seconds,
    )
    stdout = (proc.stdout or "").strip()
    data = None
    if stdout:
        try:
            data = json.loads(stdout)
        except json.JSONDecodeError:
            last = stdout.rfind("\n{")
            if last >= 0:
                try:
                    data = json.loads(stdout[last + 1:])
                except json.JSONDecodeError:
                    data = None
    if proc.returncode != 0 or not isinstance(data, dict) or not data.get("ok"):
        err = (data or {}).get("error") if isinstance(data, dict) else None
        raise RuntimeError(str(err or proc.stderr or "火花同步子进程失败")[:200])
    entries = []
    for item in data.get("protocol_targets_cache") or []:
        if not isinstance(item, dict):
            continue
        flame = item.get("flameInfo")
        if not isinstance(flame, dict):
            continue
        try:
            state = int(flame.get("state"))
        except (TypeError, ValueError):
            continue
        if state not in (1, 2, 3):
            continue
        compact = dict(item)
        compact["targetNames"] = _target_names_for_entry(account, compact)
        entries.append(compact)
    return entries


def sync_accounts(account_refs=None, timeout_seconds=150):
    """Fetch read-only conversation flame snapshots and persist into flame_cache."""
    try:
        lock_ctx = FileLock(str(_lock_path()), timeout=0)
        lock_ctx.acquire()
    except FileLockTimeout:
        return {"ok": False, "busy": True, "message": "火花状态正在同步中"}

    try:
        allowed = set(account_refs) if account_refs is not None else None
        snapshot = []
        for u in get_userData(force_reload=True) or []:
            if not isinstance(u, dict):
                continue
            if not u.get("enabled", True) or not u.get("cookies"):
                continue
            if allowed is not None and u.get("account_ref") not in allowed:
                continue
            snapshot.append(u)

        fetched = []
        errors = []
        def _run_safe(u):
            try:
                entries = _fetch_one_account(u, timeout_seconds=timeout_seconds)
                return (u, entries, None)
            except subprocess.TimeoutExpired:
                return (u, None, "读取超时")
            except Exception as exc:
                return (u, None, str(exc)[:120])

        collected = []
        if snapshot:
            with ThreadPoolExecutor(max_workers=min(3, len(snapshot))) as pool:
                futures = [pool.submit(_run_safe, u) for u in snapshot]
                for fut in as_completed(futures):
                    collected.append(fut.result())

        results = []
        now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
        for u, entries, err in collected:
            ref = u.get("account_ref")
            gen = str(u.get("login_generation") or "")
            label = u.get("username") or u.get("unique_id") or ref or "账号"
            if entries is None:
                errors.append(f"{label}: {err}")
                continue
            try:
                def mutate(accounts, ref=ref, gen=gen, entries=entries, now_iso=now_iso):
                    for acc in accounts:
                        if not isinstance(acc, dict) or acc.get("account_ref") != ref:
                            continue
                        if str(acc.get("login_generation") or "") != gen:
                            return False
                        acc["flame_cache"] = entries
                        acc["flame_cache_synced_at"] = now_iso
                        return True
                    return False

                update_user_data(mutate, force_reload=True)
                matched_count = len({t for e in entries for t in (e.get("targetNames") or [])})
                results.append({"account_ref": ref, "username": label, "flames": len(entries), "matchedTargets": matched_count})
            except Exception as exc:
                logger.warning("Flame persist failed for %s: %s", label, exc)
                errors.append(f"{label}: 保存失败")

        logger.info("Flame sync completed: accounts=%s/%s matched_targets=%s errors=%s",
                    len(results), len(snapshot),
                    sum(r["matchedTargets"] for r in results), len(errors))

        ok = bool(results) or not errors
        if results and not errors:
            msg = "火花天数与火苗状态已同步。"
        elif results:
            msg = f"部分账号已同步（{len(results)}/{len(snapshot)}），其余稍后重试。"
        else:
            msg = "本次未能读取火花数据，请稍后重试。"
        return {"ok": ok, "accounts": len(results), "total": len(snapshot), "errors": errors, "message": msg}
    finally:
        try:
            lock_ctx.release()
        except Exception:
            pass


def schedule_background_sync(account_refs=None, delay_seconds=2):
    global _BG_RUNNING
    with _STATE_LOCK:
        if _BG_RUNNING:
            return False
        _BG_RUNNING = True

    def _worker():
        global _BG_RUNNING
        try:
            time.sleep(max(0, delay_seconds))
            sync_accounts(account_refs=account_refs)
        except Exception:
            logger.warning("Background flame sync error", exc_info=True)
        finally:
            with _STATE_LOCK:
                _BG_RUNNING = False

    threading.Thread(target=_worker, daemon=True).start()
    return True


def is_running():
    with _STATE_LOCK:
        if _BG_RUNNING:
            return True
    try:
        lk = FileLock(str(_lock_path()), timeout=0)
        lk.acquire()
        lk.release()
        return False
    except FileLockTimeout:
        return True
    except Exception:
        return False
