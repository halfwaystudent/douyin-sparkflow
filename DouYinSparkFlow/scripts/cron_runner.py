import asyncio
import re
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path


LEGACY_DOCKER_COMMAND_MARKERS = (
    "docker ps --format",
    "docker exec",
)


def migrate_legacy_line(line):
    """Replace old Docker-in-Docker task commands with a local task runner."""
    if not line.strip() or line.lstrip().startswith("#"):
        return line
    if not all(marker in line for marker in LEGACY_DOCKER_COMMAND_MARKERS):
        return line

    parts = line.split(maxsplit=5)
    if len(parts) < 6:
        return line

    schedule = " ".join(parts[:5])
    command = parts[5]
    redirect_match = re.search(r"(\s+>>\s+\S+(?:\s+2>&1)?)\s*$", command)
    redirect = redirect_match.group(1) if redirect_match else ""

    if "SPARKFLOW_MANUAL_UNSENT_ONLY=1" in command:
        env_prefix = (
            "SPARKFLOW_TRIGGER_LABEL='unsent fallback' "
            "SPARKFLOW_MANUAL_RUN=1 "
            "SPARKFLOW_MANUAL_UNSENT_ONLY=1 "
            "PYTHONUNBUFFERED=1"
        )
    else:
        env_prefix = "SPARKFLOW_TRIGGER_LABEL='scheduled send'"

    return f"{schedule} env {env_prefix} bash /app/scripts/run_scheduled_task.sh{redirect}"


def migrate_legacy_crontab(path):
    """Rewrite persisted legacy task lines once, preserving other cron entries."""
    if not path.exists():
        return False

    raw = path.read_text(encoding="utf-8-sig", errors="replace")
    lines = raw.splitlines()
    migrated_lines = [migrate_legacy_line(line) for line in lines]
    if migrated_lines == lines:
        return False

    updated = "\n".join(migrated_lines)
    if updated:
        updated += "\n"
    temporary = path.with_name(f".{path.name}.migration.tmp")
    temporary.write_text(updated, encoding="utf-8")
    temporary.replace(path)
    return True


def expand_field(field, minimum, maximum, current):
    values = set()
    for part in str(field).split(","):
        part = part.strip()
        if not part:
            continue
        step = 1
        if "/" in part:
            part, raw_step = part.split("/", 1)
            step = max(1, int(raw_step))
        if part == "*":
            start, end = minimum, maximum
        elif "-" in part:
            raw_start, raw_end = part.split("-", 1)
            start, end = int(raw_start), int(raw_end)
        else:
            start = end = int(part)
        values.update(range(max(minimum, start), min(maximum, end) + 1, step))
    return current in values


def cron_dow(now):
    return (now.weekday() + 1) % 7


def field_matches(field, minimum, maximum, current, *, allow_sunday_alias=False):
    if allow_sunday_alias and current == 0:
        return expand_field(field, minimum, maximum, 0) or expand_field(field, minimum, maximum, 7)
    return expand_field(field, minimum, maximum, current)


def line_should_run(line, now):
    if "SPARKFLOW_TASK_MODE=patrol" in line:
        return False, ""
    parts = line.split(maxsplit=5)
    if len(parts) < 6:
        return False, ""
    minute, hour, day, month, weekday, command = parts
    try:
        matched = (
            field_matches(minute, 0, 59, now.minute)
            and field_matches(hour, 0, 23, now.hour)
            and field_matches(day, 1, 31, now.day)
            and field_matches(month, 1, 12, now.month)
            and field_matches(weekday, 0, 7, cron_dow(now), allow_sunday_alias=True)
        )
    except ValueError:
        return False, ""
    return matched, command


def read_crontab(path):
    if not path.exists():
        return []
    lines = []
    for raw_line in path.read_text(encoding="utf-8-sig", errors="replace").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" in line.split(maxsplit=1)[0]:
            continue
        lines.append(line)
    return lines


def reap_cron_children(children):
    """Reap our direct children; Compose init handles reparented descendants."""
    for child in tuple(children):
        if child.poll() is not None:
            children.remove(child)


def _process_idle(process):
    return process is None or process.poll() is not None


def _tick_receipt_rechecks(dispatcher, *, task_process=None, personal_process=None):
    """Run one bounded read-only check only while both send lanes are idle."""
    if not _process_idle(task_process) or not _process_idle(personal_process):
        return None
    return asyncio.run(dispatcher.tick())


def run_loop(crontab_path):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from core.personal_streak import unified_schedule_enabled
    from webui.ops import TASK_SCHEDULE_MARKERS
    unified = unified_schedule_enabled()
    if not unified:
        from core.personal_dispatcher import PersonalDispatcher
        personal = PersonalDispatcher()
    worker = None
    receipt_process = None
    next_worker_start = 0.0
    crontab_path.parent.mkdir(parents=True, exist_ok=True)
    if migrate_legacy_crontab(crontab_path):
        print(f"[cron_runner] migrated legacy task commands in {crontab_path}", flush=True)
    last_minute_key = None
    children = set()
    print(f"[cron_runner] watching {crontab_path}", flush=True)
    while True:
        reap_cron_children(children)
        if receipt_process is not None and receipt_process.poll() is not None:
            receipt_process = None
        if unified:
            if worker is not None and worker.poll() is not None:
                print(f'[cron_runner] unified worker exited rc={worker.returncode}', flush=True)
                worker = None
            if worker is None and time.monotonic() >= next_worker_start:
                next_worker_start = time.monotonic() + 30
                root = Path(__file__).resolve().parents[1]
                try:
                    worker = subprocess.Popen(['/bin/bash', str(root / 'scripts/run_scheduled_task.sh'), '--unified-scheduler'], cwd=root)
                except OSError as exc:
                    print(f'[cron_runner] unified worker unavailable: {type(exc).__name__}', flush=True)
        else:
            try:
                personal.tick()
            except Exception as exc:
                print(f"[cron_runner] personal dispatch unavailable: {type(exc).__name__}", flush=True)
        now = datetime.now()
        minute_key = now.strftime("%Y-%m-%d %H:%M")
        if minute_key != last_minute_key:
            last_minute_key = minute_key
            for line in read_crontab(crontab_path):
                if unified and any(marker in line for marker in TASK_SCHEDULE_MARKERS):
                    continue  # no old timed patrol, global recovery, or fallback
                matched, command = line_should_run(line, now)
                if matched and command:
                    print(f"[cron_runner] {now.isoformat(timespec='seconds')} run: {command}", flush=True)
                    children.add(subprocess.Popen(["/bin/bash", "-lc", command]))
        # A recheck runs in a fresh one-shot process.  If Chromium teardown is
        # unproven, process exit releases the account lock rather than poisoning
        # this long-lived scheduler and blocking future sends.
        task_process = None if unified else next(
            (child for child in children if child.poll() is None), None
        )
        personal_process = None if unified else personal.process
        if (
            receipt_process is None
            and _process_idle(task_process)
            and _process_idle(personal_process)
        ):
            root = Path(__file__).resolve().parents[1]
            try:
                receipt_process = subprocess.Popen(
                    [sys.executable, str(root / "scripts/receipt_recheck_job.py")],
                    cwd=root,
                )
                children.add(receipt_process)
            except OSError as exc:
                # Rechecks are best-effort corroboration; faults here must never
                # delay or terminate either sending scheduler.
                print(f"[cron_runner] receipt recheck unavailable: {type(exc).__name__}", flush=True)
        time.sleep(15)


if __name__ == "__main__":
    target = Path(sys.argv[1] if len(sys.argv) > 1 else "/host-spool-cron/root")
    run_loop(target)
