"""Optional cross-process Chromium admission and conservative shutdown tracking.

Set SPARKFLOW_BROWSER_CAPACITY to a positive integer in *every* role that
shares the host budget. Use the same local filesystem directory and count in
all roles; Compose already shares the browser-profiles bind mount. Blank/0
is disabled. The opt-in pool requires Linux flock semantics.

A .dirty file outlives its flock after an abrupt exit. To recover, verify
that the affected owners, Playwright drivers and Chromium trees have exited
across all relevant PID namespaces (or stop the opted-in roles and verify
that nothing remains). Only then remove the corresponding .dirty files;
never remove .lock files, which would split the flock between inodes. A
persistent profile has a separate dirty marker with the same lease ID. Do
not change the directory or raise the count as a substitute for cleanup.
"""

from __future__ import annotations

import asyncio
import errno
import hashlib
import json
import logging
import os
import socket
import sys
import uuid
from contextlib import contextmanager
from pathlib import Path

from core.browser_resources import BrowserResourceUnavailable


CAPACITY_ENV = "SPARKFLOW_BROWSER_CAPACITY"
DIRECTORY_ENV = "SPARKFLOW_BROWSER_CAPACITY_DIR"
DEFAULT_DIRECTORY = "/opt/douyin-sparkflow/state/browser-profiles/.browser-capacity"
_MAX_SLOTS = 128
_ABORT_TIMEOUT_SECONDS = 5
logger = logging.getLogger("app")


class BrowserCapacityUnavailable(BrowserResourceUnavailable):
    """Admission failed before this caller could start Playwright/Chromium."""

    def __init__(self, reason, **details):
        super().__init__({
            "check": "launch", "layer": "browser_capacity", "reason": reason,
            "errors": [reason], **details,
        })


def _try_lock(path):
    # Use a permanent inode and true kernel locks, never a soft-lock fallback.
    import fcntl

    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        os.close(fd)
        if exc.errno in (errno.EACCES, errno.EAGAIN):
            return None
        raise
    return fd


def _dirty_path(lock_path):
    return lock_path.with_suffix(".dirty")


def _is_dirty(path):
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    return True


def _write_dirty(path, record):
    with path.open("x", encoding="utf-8") as stream:
        json.dump(record, stream)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())


def _sync_directory(directory):
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def browser_capacity_enabled():
    return os.getenv(CAPACITY_ENV, "").strip() not in {"", "0"}


def _capacity_directory():
    directory = Path(os.getenv(DIRECTORY_ENV) or DEFAULT_DIRECTORY).expanduser()
    if not directory.is_absolute():
        raise BrowserCapacityUnavailable("capacity_directory_must_be_absolute")
    return directory


def _profile_lock_path(directory, profile_dir):
    # Supported account paths use the same per-account directory basename.
    # Hashing keeps identifiers out of markers and supports mount aliases.
    profile_key = hashlib.sha256(Path(profile_dir).name.encode()).hexdigest()
    return directory / f"profile-{profile_key}.lock"


def _acquire_clean_profile(directory, profile_dir):
    lock_path = _profile_lock_path(directory, profile_dir)
    fd = _try_lock(lock_path)
    if fd is None:
        raise BrowserCapacityUnavailable("profile_busy")
    try:
        if _is_dirty(_dirty_path(lock_path)):
            raise BrowserCapacityUnavailable("profile_cleanup_unproven")
        return fd, _dirty_path(lock_path)
    except BaseException:
        os.close(fd)
        raise


@contextmanager
def guard_browser_profile_mutation(profile_dir):
    """Prevent an offline profile purge from racing a lease or dirty profile."""
    if not browser_capacity_enabled():
        yield
        return
    if sys.platform != "linux":
        raise BrowserCapacityUnavailable("unsupported_lock_platform")
    directory = _capacity_directory()
    try:
        directory.mkdir(parents=True, exist_ok=True)
        fd, _ = _acquire_clean_profile(directory, profile_dir)
    except OSError as exc:
        raise BrowserCapacityUnavailable("capacity_state_io_error") from exc
    try:
        yield
    finally:
        os.close(fd)


def acquire_browser_capacity(*, profile_dir=None):
    """Take an immediate slot, optional profile guard, and a startup mutex.

    The startup mutex makes the existing memory checks and Chromium startup
    serial even if multiple already-running browsers are allowed. No async
    section occurs between checking a guard and publishing its dirty marker.
    """
    raw_count = os.getenv(CAPACITY_ENV, "").strip()
    if raw_count in {"", "0"}:
        return None
    if not raw_count.isascii() or not raw_count.isdecimal() or len(raw_count) > 3:
        raise BrowserCapacityUnavailable("invalid_capacity")
    count = int(raw_count)
    if not 1 <= count <= _MAX_SLOTS:
        raise BrowserCapacityUnavailable("invalid_capacity")
    if sys.platform != "linux":
        raise BrowserCapacityUnavailable("unsupported_lock_platform")

    directory = _capacity_directory()
    held = []
    dirty = []
    startup = None
    acquired = False
    try:
        directory.mkdir(parents=True, exist_ok=True)
        startup = _try_lock(directory / "startup.lock")
        if startup is None:
            raise BrowserCapacityUnavailable("startup_busy")
        if profile_dir is not None:
            fd, marker = _acquire_clean_profile(directory, profile_dir)
            held.append(fd)
            dirty.append(marker)

        quarantined = 0
        for slot in range(count):
            slot_lock = directory / f"slot-{slot}.lock"
            fd = _try_lock(slot_lock)
            if fd is None:
                continue
            held.append(fd)
            if _is_dirty(_dirty_path(slot_lock)):
                os.close(held.pop())
                quarantined += 1
                continue
            dirty.append(_dirty_path(slot_lock))
            break
        else:
            raise BrowserCapacityUnavailable(
                "capacity_cleanup_unproven" if quarantined else "capacity_busy",
                slots=count, quarantined=quarantined,
            )

        record = {"lease": uuid.uuid4().hex, "host": socket.gethostname(), "pid": os.getpid(),
                  "slot": slot, "markers": [p.name for p in dirty]}
        for path in dirty:
            _write_dirty(path, record)
        _sync_directory(directory)
        acquired = True
        return BrowserLease(held, dirty, startup)
    except OSError as exc:
        # A partial/unreadable marker is not evidence that reuse is safe.
        logger.error("Browser capacity state unavailable: %s", type(exc).__name__)
        raise BrowserCapacityUnavailable("capacity_state_io_error") from exc
    finally:
        if not acquired:
            for fd in held:
                os.close(fd)
            if startup is not None:
                os.close(startup)


class BrowserLease:
    def __init__(self, fds, dirty, startup):
        self._fds = fds
        self._dirty = dirty
        self._startup = startup
        self._close_task = None
        self._stop_task = None
        self.settled = False

    def _finish_startup(self):
        if self._startup is not None:
            os.close(self._startup)
            self._startup = None

    def _finish(self, *, proven):
        if not self._fds:
            return
        try:
            if proven:
                for path in self._dirty:
                    path.unlink()
                _sync_directory(self._dirty[-1].parent)
                self.settled = True
        finally:
            for fd in self._fds:
                os.close(fd)
            self._fds = []
            self._finish_startup()
            if not self.settled:
                logger.error("Browser cleanup unproven; quarantined %s", self._dirty[-1].name)

    def release_before_start(self):
        self._finish(proven=True)

    async def abort_launch(self, playwright):
        # No returned browser/context means no close acknowledgment is possible.
        # A successful driver stop alone is not proof of Chromium tree teardown.
        try:
            if playwright is not None:
                await asyncio.wait_for(playwright.stop(), _ABORT_TIMEOUT_SECONDS)
        except Exception:
            logger.warning("Playwright stop after failed browser launch was incomplete")
        finally:
            self._finish(proven=False)

    def attach(self, playwright, resource, *, persistent=False):
        """Extend existing close/stop methods without changing object identity.

        Both Chromium close and driver shutdown must succeed. Shield the single
        shared teardown tasks so cancellation of one caller doesn't free the
        lease early. A second close cannot turn a previous failure into proof.
        """
        close = resource.close
        stop = playwright.stop
        browser = resource.browser if persistent else resource
        acknowledged = False

        def on_disconnected(_browser):
            nonlocal acknowledged
            acknowledged = True

        if browser is not None:
            browser.on("disconnected", on_disconnected)

        async def do_close(args, kwargs):
            # A browser already disconnected before our explicit close has no
            # reliable close reply. The event alone may just mean a broken pipe.
            started_connected = browser is not None and browser.is_connected()
            result = await close(*args, **kwargs)
            if not started_connected or not acknowledged:
                raise RuntimeError("Chromium close was not acknowledged")
            return result

        async def tracked_close(*args, **kwargs):
            if self._close_task is None:
                self._close_task = asyncio.create_task(do_close(args, kwargs))
                self._close_task.add_done_callback(_observe_teardown)
            return await asyncio.shield(self._close_task)

        async def do_stop(args, kwargs):
            close_error = None
            try:
                try:
                    await tracked_close()
                except Exception as exc:
                    close_error = exc
                result = await stop(*args, **kwargs)
                if close_error is not None:
                    raise close_error
            except BaseException:
                self._finish(proven=False)
                raise
            self._finish(proven=True)
            return result

        async def tracked_stop(*args, **kwargs):
            if self._stop_task is None:
                self._stop_task = asyncio.create_task(do_stop(args, kwargs))
                self._stop_task.add_done_callback(_observe_teardown)
            return await asyncio.shield(self._stop_task)

        resource.close = tracked_close
        playwright.stop = tracked_stop
        self._finish_startup()


async def start_leased_browser(lease, factory, prepare, launch, *, persistent=False):
    """Start a browser and bind the pre-existing lease to its lifecycle."""
    try:
        if prepare is not None:
            prepare("launch")
        starter = factory()
    except BaseException:
        lease.release_before_start()
        raise
    runtime = None
    try:
        runtime = await starter.start()
        resource = await launch(runtime)
        lease.attach(runtime, resource, persistent=persistent)
        return runtime, resource
    except BaseException:
        await lease.abort_launch(runtime)
        raise


def _observe_teardown(task):
    # A stage timeout may cancel the final waiter, not the shared teardown.
    if not task.cancelled():
        task.exception()
