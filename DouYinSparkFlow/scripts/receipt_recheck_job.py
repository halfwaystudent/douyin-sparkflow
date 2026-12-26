"""Run at most one due receipt-only delayed readback, then exit."""

from __future__ import annotations

import asyncio
import json
import logging
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core import receipt_recheck


async def main() -> int:
    # A timer may fire during a manual send. Leave pending jobs unclaimed
    # until the next tick so a busy browser does not consume a one-shot check.
    if receipt_recheck.task_run_active():
        return 0
    result = await receipt_recheck.dispatch_once()
    # The dispatcher schema contains only status, an opaque attempt id and a
    # bounded reason token; it never includes target/conversation/message data.
    print(json.dumps(result, ensure_ascii=False, sort_keys=True), flush=True)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(asyncio.run(main()))
    except Exception as exc:
        logging.error("Receipt recheck job failed: %s", type(exc).__name__)
        raise SystemExit(1)
