"""Local-only regression tests for leased Chromium and process cleanup."""
import asyncio
import json
import os
from pathlib import Path
import select
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from core import browser, browser_capacity as cap
from core.browser_resources import BrowserResourceUnavailable
from scripts.cron_runner import reap_cron_children


@pytest.fixture
def pool(monkeypatch, tmp_path):
    if sys.platform != "linux":
        pytest.skip("opt-in capacity needs Linux flock")
    path = tmp_path / "capacity"
    monkeypatch.setenv(cap.CAPACITY_ENV, "1")
    monkeypatch.setenv(cap.DIRECTORY_ENV, str(path))
    return path


def reason(expected, **kwargs):
    with pytest.raises(cap.BrowserCapacityUnavailable) as result:
        cap.acquire_browser_capacity(**kwargs)
    assert result.value.details["layer"] == "browser_capacity"
    assert result.value.details["reason"] == expected


def test_opt_out_and_invalid_config(monkeypatch, tmp_path):
    path = tmp_path / "unused"
    monkeypatch.setenv(cap.DIRECTORY_ENV, str(path))
    for opt_out in (None, "", "0"):
        if opt_out is None:
            monkeypatch.delenv(cap.CAPACITY_ENV, raising=False)
        else:
            monkeypatch.setenv(cap.CAPACITY_ENV, opt_out)
        assert cap.acquire_browser_capacity(profile_dir="unused") is None
    assert not path.exists()
    for invalid in ("-1", "abc", "129", "1.5"):
        monkeypatch.setenv(cap.CAPACITY_ENV, invalid)
        reason("invalid_capacity")
    monkeypatch.setenv(cap.CAPACITY_ENV, "1")
    if sys.platform == "linux":
        monkeypatch.setenv(cap.DIRECTORY_ENV, "relative")
        reason("capacity_directory_must_be_absolute")


def test_cross_process_contention_and_hard_exit_quarantine(pool, monkeypatch):
    child_code = '''
import sys
from core.browser_capacity import acquire_browser_capacity
lease = acquire_browser_capacity(profile_dir="profiles/fake")
lease._finish_startup()
print("ready", flush=True)
sys.stdin.read()
'''
    # Only this test helper is killed; no actual browser, sender, or login process.
    with subprocess.Popen([sys.executable, "-c", child_code], stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE, text=True) as process:
        try:
            assert select.select([process.stdout], [], [], 10)[0]
            assert process.stdout.readline().strip() == "ready"
            reason("capacity_busy")
            reason("profile_busy", profile_dir="alias/fake")
        finally:
            process.kill()
            process.wait(timeout=5)
    reason("capacity_cleanup_unproven")
    reason("profile_cleanup_unproven", profile_dir="alias/fake")
    markers = list(pool.glob("*.dirty"))
    assert len(markers) == 2
    records = [json.loads(path.read_text()) for path in markers]
    assert records[0] == records[1]
    assert sorted(records[0]["markers"]) == sorted(path.name for path in markers)
    # Other slots remain available; raising capacity is not proof for this profile.
    monkeypatch.setenv(cap.CAPACITY_ENV, "2")
    cap.acquire_browser_capacity(profile_dir="other").release_before_start()
    reason("profile_cleanup_unproven", profile_dir="alias/fake")
    # After the test helper is reaped (it launched no browser), clear only its
    # markers; permanent lock inodes are still present for future holders.
    locks = {path.name: path.stat().st_ino for path in pool.glob("*.lock")}
    for path in markers:
        path.unlink()
    cap.acquire_browser_capacity(profile_dir="alias/fake").release_before_start()
    assert locks == {path.name: path.stat().st_ino for path in pool.glob("*.lock")}


class FakeChromium:
    def __init__(self, *, acknowledge=True):
        self.connected = True
        self._disconnected = None
        self.acknowledge = acknowledge

    def on(self, name, callback):
        assert name == "disconnected"
        self._disconnected = callback

    def is_connected(self):
        return self.connected

    async def close(self):
        if self.acknowledge:
            self.connected = False
            self._disconnected(self)


def test_startup_gate_and_cancellation_hold_slot_until_driver_stop(pool, monkeypatch):
    monkeypatch.setenv(cap.CAPACITY_ENV, "2")

    async def run():
        runtime = SimpleNamespace()
        chromium = FakeChromium()
        entered_stop = asyncio.Event()
        finish_stop = asyncio.Event()

        async def driver_stop():
            entered_stop.set()
            await finish_stop.wait()

        runtime.stop = driver_stop
        lease = cap.acquire_browser_capacity()
        reason("startup_busy")
        lease.attach(runtime, chromium)
        second = cap.acquire_browser_capacity()
        second._finish_startup()
        reason("capacity_busy")
        waiter = asyncio.create_task(runtime.stop())
        await entered_stop.wait()
        assert not chromium.connected
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        reason("capacity_busy")
        finish_stop.set()
        await runtime.stop()
        cap.acquire_browser_capacity().release_before_start()
        second.release_before_start()
        assert not list(pool.glob("*.dirty"))

    asyncio.run(run())


@pytest.mark.parametrize("failure", ["browser", "driver", "no_ack", "already_disconnected"])
def test_failed_cleanup_quarantines_slot_and_profile(pool, failure):
    async def run():
        chromium = FakeChromium(acknowledge=failure != "no_ack")
        context = SimpleNamespace(browser=chromium, close=chromium.close)
        runtime = SimpleNamespace(stop=AsyncMock())
        if failure == "browser":
            context.close = AsyncMock(side_effect=RuntimeError("close failed"))
        if failure == "driver":
            runtime.stop.side_effect = RuntimeError("stop failed")
        driver_stop = runtime.stop
        lease = cap.acquire_browser_capacity(profile_dir="profile")
        lease.attach(runtime, context, persistent=True)
        if failure == "already_disconnected":
            await chromium.close()  # Event arrived outside our tracked close.
        for _ in range(2):
            with pytest.raises(RuntimeError):
                await runtime.stop()
        driver_stop.assert_awaited_once()
        assert len(list(pool.glob("*.dirty"))) == 2
        reason("capacity_cleanup_unproven")
        reason("profile_cleanup_unproven", profile_dir="profile")

    asyncio.run(run())


def test_prepare_rejection_releases_but_ambiguous_launch_quarantines(pool):
    async def run():
        starter = SimpleNamespace(start=AsyncMock())

        def low_ram(_stage):
            raise BrowserResourceUnavailable({"layer": "host"})

        with pytest.raises(BrowserResourceUnavailable):
            await cap.start_leased_browser(cap.acquire_browser_capacity(), lambda: starter, low_ram, AsyncMock())
        starter.start.assert_not_awaited()
        assert not list(pool.glob("*.dirty"))

        runtime = SimpleNamespace(stop=AsyncMock())
        starter.start.return_value = runtime
        launch = AsyncMock(side_effect=RuntimeError("launch lost its driver reply"))
        with pytest.raises(RuntimeError, match="driver reply"):
            await cap.start_leased_browser(cap.acquire_browser_capacity(), lambda: starter, lambda _: None, launch)
        runtime.stop.assert_awaited_once()
        reason("capacity_cleanup_unproven")

    asyncio.run(run())


def test_network_preflight_does_not_retry_a_capacity_denial(monkeypatch):
    denied = cap.BrowserCapacityUnavailable("capacity_busy")
    launch = AsyncMock(side_effect=denied)
    monkeypatch.setattr(browser, "get_browser", launch)
    monkeypatch.setattr(browser, "douyin_network_modes", lambda: ("direct", "mihomo"))
    with pytest.raises(cap.BrowserCapacityUnavailable) as outcome:
        asyncio.run(browser.select_douyin_network_mode("about:blank"))
    assert outcome.value is denied
    launch.assert_awaited_once()


def test_login_denial_preserves_profile_and_returns_503(pool, tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    import login_desktop_server as desktop

    profile = tmp_path / "profile"
    cookie_file = profile / "Default" / "Cookies"
    cookie_file.parent.mkdir(parents=True)
    cookie_file.write_text("local-test-data")
    monkeypatch.delenv("LOGIN_DESKTOP_API_TOKEN", raising=False)
    monkeypatch.delenv("LOGIN_DESKTOP_API_TOKEN_FILE", raising=False)
    monkeypatch.setenv("LOGIN_DESKTOP_API_BIND_ADDRESS", "127.0.0.1")
    monkeypatch.setattr(desktop, "PROFILE_DIR", profile)
    monkeypatch.setattr(desktop, "manager", desktop.LoginDesktopManager())
    monkeypatch.setattr(desktop.manager, "_select_network_route", AsyncMock(return_value={"mode": "direct"}))
    # Simulate a previous login/driver that may still own this profile.
    lease = cap.acquire_browser_capacity(profile_dir=profile)
    lease._finish(proven=False)
    client = TestClient(desktop.app)
    for endpoint in ("/open-login", "/close", "/reset"):
        response = client.post(endpoint, json={})
        assert response.status_code == 503
        assert response.json()["code"] == "browser_capacity_unavailable"
        assert response.headers["Retry-After"] == "5"
        assert cookie_file.read_text() == "local-test-data"


def test_account_login_deferral_does_not_publish_pending_marker(pool, tmp_path, monkeypatch):
    import login_desktop_server as desktop
    from core.login_profile import resolve_account_profile

    monkeypatch.setenv("LOGIN_ACCOUNT_PROFILE_ROOT", str(tmp_path / "accounts"))
    monkeypatch.setenv("LOGIN_ACCOUNT_LOCK_ROOT", str(tmp_path / "account-locks"))
    selector = {"account_ref": "account-ref", "unique_id": "42", "login_generation": "generation"}
    account = resolve_account_profile(selector)
    manager = desktop.LoginDesktopManager()
    monkeypatch.setattr(manager, "_select_network_route", AsyncMock(return_value={"mode": "direct"}))
    blocker = cap.acquire_browser_capacity()
    blocker._finish_startup()
    try:
        with pytest.raises(cap.BrowserCapacityUnavailable, match="capacity_busy"):
            asyncio.run(manager.open_login(account_profile=selector))
        assert not account.profile_dir.exists()
        assert manager._account_guard is None
        assert manager._active_profile_mode == "staging"
    finally:
        blocker.release_before_start()


def test_compose_reuses_shared_mount_and_inits_browser_roles():
    import re

    compose = (Path(__file__).resolve().parents[2] / "docker-compose.yml").read_text()
    for name in ("web", "scheduler", "task", "login-desktop"):
        services = compose.split(f"\n  {name}:\n", 1)[1]
        block = re.split(r"\n  [a-z-]+:\n", services, maxsplit=1)[0]
        assert "    init: true" in block
        assert f"SPARKFLOW_BROWSER_CAPACITY_DIR: {cap.DEFAULT_DIRECTORY}" in block
        assert "SPARKFLOW_BROWSER_CAPACITY: ${SPARKFLOW_BROWSER_CAPACITY:-0}" in block
        assert "./state/browser-profiles:/opt/douyin-sparkflow/state/browser-profiles" in block


@pytest.mark.skipif(sys.platform != "linux", reason="waitid(WNOWAIT) is Linux-only here")
def test_cron_reaps_completed_direct_child_without_touching_running_one():
    with subprocess.Popen([sys.executable, "-c", "pass"]) as exited:
        with subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"],
                              stdin=subprocess.PIPE) as active:
            os.waitid(os.P_PID, exited.pid, os.WEXITED | os.WNOWAIT)
            children = {active, exited}
            reap_cron_children(children)
            assert children == {active}
            assert active.poll() is None
            assert exited.returncode == 0
            with pytest.raises(ChildProcessError):
                os.waitpid(exited.pid, os.WNOHANG)
            active.stdin.close()
            active.wait(timeout=5)


@pytest.mark.parametrize("persistent", [False, True])
def test_actual_browser_lifecycle_on_blank_only(pool, tmp_path, monkeypatch, persistent):
    if not os.getenv("PLAYWRIGHT_BROWSERS_PATH"):
        pytest.skip("set PLAYWRIGHT_BROWSERS_PATH to an installed local browser bundle")
    monkeypatch.setattr(browser, "ensure_browser_resources", lambda _: None)
    monkeypatch.setattr(browser, "_headless_for", lambda *_: True)
    monkeypatch.setenv("SPARKFLOW_FINGERPRINT_BROWSER_ENABLED", "0")

    async def run():
        if persistent:
            runtime, owner, _ = await browser.get_persistent_browser_context(
                "local-fixture", root=tmp_path / "profiles", network_mode="direct",
            )
        else:
            runtime, owner = await browser.get_browser(network_mode="direct")
        try:
            page = await owner.new_page()
            await page.goto("about:blank")
            reason("capacity_busy")
            # Browser close by itself still doesn't release the driver's lease.
            await owner.close()
            reason("capacity_busy")
        finally:
            await runtime.stop()
        assert not list(pool.glob("*.dirty"))

    asyncio.run(run())
