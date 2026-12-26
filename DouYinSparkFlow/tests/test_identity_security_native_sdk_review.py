"""Native-IM identity-header review contract, entirely offline.

The production core is intentionally not changed by this review.  These tests
exercise the reviewed delta: publish the one force-refreshed identity through
the current live ``@pc-im/im`` SDK and make the Playwright route a validator
only, while preserving privacy, challenge, and single-dispatch invariants.
"""
from __future__ import annotations

import ast
import asyncio
import json
from pathlib import Path
import shutil
import subprocess

import pytest

from core import identity_security
from core.im_request import inject_identity_security_headers
from tests.test_im_request import map_field, request_fixture


NODE = shutil.which("node")
ROOT = Path(__file__).resolve().parents[1]
TOKEN = "fixture-native-token"
DEVICE = "1234567890"
KEY = b"native-sdk-review-key-32-bytes!!"


class CaptureRefreshPage:
    def __init__(self):
        self.script = None
        self.arg = None

    async def evaluate(self, script, arg=None):
        self.script = script
        self.arg = arg
        return {
            "ok": True,
            "source": "official_sdk",
            "identity_security_param": json.dumps({"token": TOKEN}, separators=(",", ":")),
            "real_device_id": DEVICE,
            "nativeUpdated": True,
        }


def _refresh_source():
    page = CaptureRefreshPage()
    gate = identity_security.IdentitySecurityGate(object(), key=KEY)
    gate.page = page
    result = asyncio.run(gate.refresh(page, timeout_ms=321))
    assert result == {
        "ok": True,
        "tokenPresent": True,
        "deviceShape": "decimal",
        "aid": "2906",
    }
    assert page.arg == {"timeoutMs": 321}
    return page.script


def _run_refresh_vm(*, mode="success", repeats=1):
    if NODE is None:
        pytest.skip("node is required for the offline JavaScript contract")
    program = r"""
const vm = require('vm');
const refreshSource = JSON.parse(process.argv[1]);
const mode = process.argv[2];
const repeats = Number(process.argv[3]);
const calls = {
  providerInstance: 0, forceRefresh: 0, retryTrue: 0,
  remoteGet: 0, remoteRequestDot: 0, getSdk: 0,
  update: 0, send: 0, updateBySdk: [0, 0],
  headerKeysValid: true, headerValuesValid: true,
};
const order = [];
const makeSdk = index => {
  const sdk = {sendMessage() { calls.send += 1; }};
  Object.defineProperty(sdk, 'updateSendMessageHeaders', {
    enumerable: true,
    value: async headers => {
      order.push(`update-${index}`);
      calls.update += 1;
      calls.updateBySdk[index] += 1;
      calls.headerKeysValid = calls.headerKeysValid &&
        JSON.stringify(Object.keys(headers || {}).sort()) === JSON.stringify([
          'identity_security_aid',
          'identity_security_device_id',
          'identity_security_token',
        ]);
      calls.headerValuesValid = calls.headerValuesValid &&
        headers.identity_security_token === '{"token":"fixture-native-token"}' &&
        headers.identity_security_device_id === '1234567890' &&
        headers.identity_security_aid === '2906';
    },
  });
  return sdk;
};
const sdks = [makeSdk(0), makeSdk(1)];
const manager = {
  getImSdkInstance() {
    calls.getSdk += 1;
    order.push('get-sdk');
    // The provider force call identifies the current attempt.  This makes a
    // second refresh expose a replacement live SDK without depending on how
    // many times an implementation revalidates the manager during one attempt.
    return sdks[Math.min(Math.max(calls.forceRefresh - 1, 0), 1)];
  },
};
const remoteModule = {
  Context: {instance: {imSdkService: {imSdkManager: manager}}},
};
const remote = {
  async get(request) {
    calls.remoteGet += 1;
    if (request === '.') calls.remoteRequestDot += 1;
    order.push('remote-get');
    return () => remoteModule;
  },
};
const providerExport = {
  Kp: {
    instance(options) {
      calls.providerInstance += 1;
      if (!options || options.aid !== 2906) throw new Error('wrong aid');
      return {
        async getIdentitySecurityToken(scene, retry) {
          calls.forceRefresh += 1;
          if (retry === true) calls.retryTrue += 1;
          order.push('force-refresh');
          if (!scene || scene.scene !== 'im_send_msg') throw new Error('wrong scene');
          if (mode === 'challenge') throw {data: {need_verify: 1}};
          return {
            identity_security_param: '{"token":"fixture-native-token"}',
            real_device_id: '1234567890',
          };
        },
      };
    },
  },
};
const context = {setTimeout, clearTimeout};
context.globalThis = context;
context.__sparkflowIdentityProviderExport = providerExport;
context['__VMOK_@pc-im/im:1.0.0.1257__'] = remote;
if (mode === 'duplicate-remote') {
  context['__VMOK_@pc-im/im:1.0.0.1258__'] = remote;
}
vm.createContext(context);
const refresh = vm.runInContext(`(${refreshSource})`, context, {filename: 'native-refresh.js'});
(async () => {
  const results = [];
  for (let index = 0; index < repeats; index += 1) {
    const value = await refresh({timeoutMs: 1000});
    // Deliberately emit only booleans/error category and call metadata.  Raw
    // token/device values returned by the browser function never enter output.
    results.push({
      ok: value && value.ok === true,
      verify: value && value.verify === true,
      error: String(value && value.error || ''),
    });
  }
  console.log(JSON.stringify({results, calls, order}));
})().catch(error => { console.error(error && error.stack || String(error)); process.exitCode = 1; });
"""
    completed = subprocess.run(
        [NODE, "-e", program, json.dumps(_refresh_source()), mode, str(repeats)],
        text=True,
        capture_output=True,
        check=False,
        timeout=10,
    )
    assert completed.returncode == 0, completed.stderr
    return json.loads(completed.stdout)


def test_force_refresh_updates_the_authoritative_live_sdk_once_without_sending():
    result = _run_refresh_vm()
    assert result["results"] == [{"ok": True, "verify": False, "error": ""}]
    calls = result["calls"]
    assert calls["providerInstance"] == 1
    assert calls["forceRefresh"] == calls["retryTrue"] == 1
    assert calls["remoteGet"] == calls["remoteRequestDot"] == 1
    assert calls["getSdk"] >= 1
    assert calls["update"] == 1
    assert calls["send"] == 0
    assert calls["headerKeysValid"] is True
    assert calls["headerValuesValid"] is True
    assert result["order"].index("force-refresh") < result["order"].index("update-0")


def test_each_refresh_re_resolves_and_updates_the_current_manager_instance():
    result = _run_refresh_vm(repeats=2)
    calls = result["calls"]
    assert [item["ok"] for item in result["results"]] == [True, True]
    assert calls["forceRefresh"] == calls["retryTrue"] == 2
    assert calls["update"] == 2
    assert calls["updateBySdk"] == [1, 1]
    assert calls["send"] == 0


def test_ambiguous_pc_im_remote_fails_closed_before_sdk_mutation():
    result = _run_refresh_vm(mode="duplicate-remote")
    assert result["results"][0]["ok"] is False
    assert result["calls"]["update"] == 0
    assert result["calls"]["send"] == 0


def test_identity_challenge_is_one_force_refresh_and_zero_update_or_send():
    result = _run_refresh_vm(mode="challenge")
    assert result["results"] == [
        {"ok": False, "verify": True, "error": "verification_required"}
    ]
    assert result["calls"]["forceRefresh"] == 1
    assert result["calls"]["retryTrue"] == 1
    assert result["calls"]["update"] == 0
    assert result["calls"]["send"] == 0


def test_sdk_update_rejection_fails_refresh_without_returning_identity():
    if NODE is None:
        pytest.skip("node is required for the offline JavaScript contract")
    program = r"""
const vm = require('vm');
const source = JSON.parse(process.argv[1]);
const calls = {force: 0, update: 0, send: 0};
const context = {setTimeout, clearTimeout};
context.globalThis = context;
context.__sparkflowIdentityProviderExport = {Kp:{instance(){return {
  async getIdentitySecurityToken(_scene, retry) {
    calls.force += retry === true ? 1 : 0;
    return {identity_security_param:'{"token":"fixture-native-token"}', real_device_id:'1234567890'};
  }
};}}};
const sdk = {
  async updateSendMessageHeaders(){calls.update += 1; throw new Error('update failed');},
  sendMessage(){calls.send += 1;}
};
const manager = {getImSdkInstance(){return sdk;}};
const remoteModule = {Context:{instance:{imSdkService:{imSdkManager:manager}}}};
context['__VMOK_@pc-im/im:1.0.0.1257__'] = {
  async get(){return () => remoteModule;}
};
vm.createContext(context);
const refresh = vm.runInContext(`(${source})`, context);
refresh({timeoutMs:1000}).then(value => console.log(JSON.stringify({
  result:{ok:value.ok === true, verify:value.verify === true, error:String(value.error || '')}, calls
})), error => {console.error(error); process.exitCode=1;});
"""
    completed = subprocess.run(
        [NODE, "-e", program, json.dumps(_refresh_source())],
        text=True,
        capture_output=True,
        check=False,
        timeout=10,
    )
    assert completed.returncode == 0, completed.stderr
    result = json.loads(completed.stdout)
    assert result == {
        "result": {"ok": False, "verify": False, "error": "provider_failed"},
        "calls": {"force": 1, "update": 1, "send": 0},
    }


class FakeRequest:
    def __init__(self, raw):
        self.post_data_buffer = raw
        self.method = "POST"
        self.url = "https://imapi.douyin.com/v1/message/send"


class FakeRoute:
    def __init__(self, raw):
        self.request = FakeRequest(raw)
        self.continued = []
        self.aborted = 0
        self.fallbacks = 0

    async def continue_(self, **kwargs):
        self.continued.append(kwargs)

    async def abort(self):
        self.aborted += 1

    async def fallback(self):
        self.fallbacks += 1


class BlockingRoute(FakeRoute):
    def __init__(self, raw, entered, release):
        super().__init__(raw)
        self.entered = entered
        self.release = release

    async def continue_(self, **kwargs):
        self.continued.append(kwargs)
        self.entered.set()
        await self.release.wait()


def _identity_request(token=TOKEN, device=DEVICE):
    return inject_identity_security_headers(
        request_fixture(),
        {
            "identity_security_token": json.dumps({"token": token}, separators=(",", ":")),
            "identity_security_device_id": device,
            "identity_security_aid": "2906",
        },
    )


def _missing_identity_request():
    raw = request_fixture()
    for entry in (
        map_field(15, "identity_security_token", json.dumps({"token": "PRIVATE IDENTITY"})),
        map_field(15, "identity_security_device_id", "9988776655"),
        map_field(15, "identity_security_aid", "2906"),
    ):
        raw = raw.replace(entry, b"")
    return raw


def _armed_gate():
    gate = identity_security.IdentitySecurityGate(object(), key=KEY)
    gate.page = object()
    gate.expected = identity_security._fingerprint_values(TOKEN, DEVICE, KEY)
    gate._native_ready = True
    gate.arm()
    return gate


def test_matching_original_protobuf_is_continued_byte_for_byte_without_override():
    raw = _identity_request()
    gate = _armed_gate()
    route = FakeRoute(raw)
    asyncio.run(gate._handle_send(route))
    assert route.request.post_data_buffer is raw
    assert route.continued == [{}]
    assert route.aborted == 0
    assert gate.snapshot()["spent"] is True


@pytest.mark.parametrize(
    "raw",
    [_identity_request(token="different-token"), _missing_identity_request()],
    ids=["hmac-mismatch", "missing-three-fields"],
)
def test_route_rejects_nonmatching_original_protobuf_instead_of_rewriting(raw):
    gate = _armed_gate()
    route = FakeRoute(raw)
    asyncio.run(gate._handle_send(route))
    assert route.continued == []
    assert route.aborted == 1
    assert gate.snapshot()["spent"] is True
    assert gate.snapshot()["armed"] is False
    second = FakeRoute(_identity_request())
    asyncio.run(gate._handle_send(second))
    assert second.continued == []
    assert second.aborted == 1


def test_concurrent_matching_callbacks_continue_only_one_original_request():
    async def exercise():
        gate = _armed_gate()
        entered = asyncio.Event()
        release = asyncio.Event()
        first = BlockingRoute(_identity_request(), entered, release)
        second = FakeRoute(_identity_request())
        first_task = asyncio.create_task(gate._handle_send(first))
        await entered.wait()
        second_task = asyncio.create_task(gate._handle_send(second))
        await asyncio.sleep(0)
        release.set()
        await asyncio.gather(first_task, second_task)
        return gate, first, second

    gate, first, second = asyncio.run(exercise())
    assert first.continued == [{}]
    assert second.continued == []
    assert first.aborted + second.aborted == 1
    assert gate.snapshot()["sendCount"] == 2
    assert gate.snapshot()["spent"] is True


def _function_source(path, name):
    text = path.read_text(encoding="utf-8")
    tree = ast.parse(text)
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name:
            return ast.get_source_segment(text, node) or ""
    raise AssertionError(f"missing function {name}")


def test_task_source_has_one_refresh_and_one_enter_site_with_challenge_before_both():
    tasks_path = ROOT / "core" / "tasks.py"
    sender = _function_source(tasks_path, "_do_user_task_locked")
    dispatch = _function_source(tasks_path, "_dispatch_browser_enter_if_current")
    assert sender.count("identity_gate.refresh(page)") == 1
    assert sender.count("identity_gate.arm()") == 1
    assert dispatch.count('chat_input.press("Enter")') == 1
    refresh_at = sender.index("identity_gate.refresh(page)")
    arm_at = sender.index("identity_gate.arm()")
    enter_dispatch_at = sender.index("_dispatch_browser_enter_if_current(")
    assert refresh_at < arm_at < enter_dispatch_at


def test_public_refresh_metadata_and_snapshot_do_not_retain_raw_identity_values():
    page = CaptureRefreshPage()
    gate = identity_security.IdentitySecurityGate(object(), key=KEY)
    gate.page = page
    result = asyncio.run(gate.refresh(page))
    public = json.dumps(
        {"refresh": result, "snapshot": gate.snapshot()},
        ensure_ascii=True,
        sort_keys=True,
    )
    assert TOKEN not in public
    assert DEVICE not in public
