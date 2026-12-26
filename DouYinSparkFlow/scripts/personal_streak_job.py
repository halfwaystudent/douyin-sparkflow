"""Internal scheduler entry point; ownership and preferences are re-read by the sender."""

import asyncio
import logging
import os
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.tasks import runTasks


if __name__ == "__main__":
    try:
        status = asyncio.run(runTasks())
        if status == 'deferred_personal_pre_send':
            raise SystemExit(76)
        if status == 'personal_batch_partial':
            raise SystemExit(77)
        scoped = bool(os.getenv('SPARKFLOW_PERSONAL_ACCOUNT_REF'))
        if scoped and status in {'skipped_no_runnable_accounts', 'skipped_no_enabled_accounts'}:
            raise SystemExit(78)
        paused_account = scoped and status == 'skipped_sending_paused'
        raise SystemExit(75 if status == 'skipped_task_in_progress' or paused_account else 0)
    except Exception as exc:
        logging.error("Personal scheduled job failed: %s", type(exc).__name__)
        raise SystemExit(1)
