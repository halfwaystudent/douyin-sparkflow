import asyncio
import json
from unittest.mock import AsyncMock

from core import identity_security
from tests.test_im_request import map_field, request_fixture


class FakeRequest:
    def __init__(self, raw, *, method="POST", url="https://imapi.douyin.com/v1/message/send"):
        self.post_data_buffer = raw
        self.url = url
        self.method = method


class FakeRoute:
    def __init__(self, raw, **request_kwargs):
        self.request = FakeRequest(raw, **request_kwargs)
        self.continued = []
        self.aborted = 0
        self.fallbacks = 0

    async def continue_(self, **kwargs):
        self.continued.append(kwargs)

    async def abort(self):
        self.aborted += 1

    async def fallback(self):
        self.fallbacks += 1


class FakePage:
    def __init__(self, values=None):
        self.values = list(values or [])
        self.add_init_script = AsyncMock()
        self.route = AsyncMock()
        self.unroute = AsyncMock()

    async def evaluate(self, _script, _arg=None):
        return self.values.pop(0) if self.values else None


class FakeContext:
    pass


def _stripped_request():
    raw = request_fixture()
    for entry in (
        map_field(15, "identity_security_token", json.dumps({"token": "PRIVATE IDENTITY"})),
        map_field(15, "identity_security_device_id", "9988776655"),
        map_field(15, "identity_security_aid", "2906"),
    ):
        raw = raw.replace(entry, b"")
    return raw


def _ready_gate(page=None):
    page = page or FakePage()
    gate = identity_security.IdentitySecurityGate(FakeContext(), key=b"k" * 32)
    gate.page = page
    gate.expected = identity_security._fingerprint_values("PRIVATE IDENTITY", "9988776655", b"k" * 32)
    gate._headers = None
    gate._native_ready = True
    gate.arm()
    return gate


def test_install_and_close_routes_are_page_scoped_and_symmetric():
    page = FakePage()
    gate = identity_security.IdentitySecurityGate(FakeContext(), key=b"k" * 32)
    asyncio.run(gate.install(page))
    assert gate.snapshot()["installed"] is True
    page.add_init_script.assert_awaited_once()
    capture_script = page.add_init_script.await_args.args[0]
    assert "modules[97284]" in capture_script
    assert "id === 60867" in capture_script
    assert "__sparkflowIdentityProviderExport" in capture_script
    page.route.assert_awaited_once()
    asyncio.run(gate.close())
    assert gate.snapshot()["installed"] is False
    page.unroute.assert_awaited_once()


def test_refresh_accepts_official_sdk_result_and_keeps_snapshot_secret_free():
    page = FakePage([{
        "ok": True,
        "source": "official_sdk",
        "nativeUpdated": True,
        "identity_security_param": json.dumps({"token": "fresh"}, separators=(",", ":")),
        "real_device_id": "1234567890",
    }])
    gate = identity_security.IdentitySecurityGate(FakeContext(), key=b"k" * 32)
    gate.page = page
    result = asyncio.run(gate.refresh(page))
    assert result == {"ok": True, "tokenPresent": True, "deviceShape": "decimal", "aid": "2906"}
    assert gate.snapshot()["refreshCount"] == 1
    serialized = json.dumps(gate.snapshot())
    assert '"token":"fresh"' not in serialized
    assert "1234567890" not in serialized


def test_refresh_challenge_fail_closes_before_arm():
    page = FakePage([{"ok": False, "verify": True, "error": "verification_required"}])
    gate = identity_security.IdentitySecurityGate(FakeContext(), key=b"k" * 32)
    gate.page = page
    try:
        asyncio.run(gate.refresh(page))
    except identity_security.IdentitySecurityError as exc:
        assert exc.verification is True
        assert exc.category == "identity_verification_required"
    else:
        raise AssertionError("challenge was accepted")
    assert gate.snapshot()["armed"] is False
    assert gate.snapshot()["sendCount"] == 0


def test_provider_unavailable_has_no_fetch_fallback():
    page = FakePage([{"ok": False, "error": "provider_unavailable"}])
    gate = identity_security.IdentitySecurityGate(FakeContext(), key=b"k" * 32)
    gate.page = page
    try:
        asyncio.run(gate.refresh(page))
    except identity_security.IdentitySecurityError as exc:
        assert "provider_unavailable" in str(exc)
    else:
        raise AssertionError("missing provider was accepted")


def test_gate_injects_and_continues_exactly_once():
    gate = _ready_gate()
    first = FakeRoute(request_fixture())
    asyncio.run(gate._handle_send(first))
    assert first.aborted == 0
    assert len(first.continued) == 1
    assert first.continued[0] == {}
    assert gate.snapshot()["spent"] is True
    assert gate.snapshot()["injectedValid"] is True
    second = FakeRoute(request_fixture())
    asyncio.run(gate._handle_send(second))
    assert second.aborted == 1
    assert gate.snapshot()["reason"] == "duplicate_send_request"


def test_non_post_is_not_owned_by_gate():
    gate = _ready_gate()
    route = FakeRoute(b"", method="GET")
    asyncio.run(gate._handle_send(route))
    assert route.fallbacks == 1
    assert gate.snapshot()["sendCount"] == 0


def test_closed_gate_aborts_send():
    gate = identity_security.IdentitySecurityGate(FakeContext(), key=b"k" * 32)
    gate.page = FakePage()
    route = FakeRoute(_stripped_request())
    asyncio.run(gate._handle_send(route))
    assert route.aborted == 1
    assert gate.snapshot()["reason"] == "send_while_gate_closed"


def test_continue_failure_records_unknown_outcome():
    gate = _ready_gate()
    route = FakeRoute(request_fixture())
    route.continue_ = AsyncMock(side_effect=RuntimeError("transport"))
    try:
        asyncio.run(gate._handle_send(route))
    except RuntimeError:
        pass
    else:
        raise AssertionError("continue failure was swallowed")
    assert gate.snapshot()["reason"] == "send_outcome_unknown"
    assert gate.snapshot()["spent"] is False
    assert gate.snapshot()["armed"] is False
    assert gate.snapshot()["claimed"] is True
