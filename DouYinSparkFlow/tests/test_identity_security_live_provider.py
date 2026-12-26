"""Offline contract tests for the live douyin_creator_data identity provider hook.

These tests execute the injected JavaScript with Node's VM.  They model the
relevant Webpack 5 ordering instead of loading any Douyin bundle or token.
"""
import asyncio
import json
import shutil
import subprocess

import pytest
from unittest.mock import AsyncMock

from core import identity_security


NODE = shutil.which("node")


class CapturePage:
    def __init__(self):
        self.add_init_script = AsyncMock()
        self.route = AsyncMock()
        self.unroute = AsyncMock()

    async def evaluate(self, _script, _arg=None):
        return None


def _capture_init_script():
    page = CapturePage()
    gate = identity_security.IdentitySecurityGate(object(), key=b"k" * 32)
    asyncio.run(gate.install(page))
    page.add_init_script.assert_awaited_once()
    return page.add_init_script.await_args.args[0]


def _run_node(script, scenario):
    if NODE is None:
        pytest.skip("node is required for the offline JavaScript hook contract")
    program = r"""
const vm = require('vm');
const initScript = JSON.parse(process.argv[1]);
const scenario = process.argv[2];
const context = {};
context.globalThis = context;
vm.createContext(context);
vm.runInContext(initScript, context, {filename: 'identity-init.js'});

const calls = [];
const providerExport = {
  Kp: {
    instance(options) {
      calls.push(['instance', options && options.aid]);
      return {getIdentitySecurityToken() { throw new Error('not called here'); }};
    }
  }
};
const baseRequire = id => {
  calls.push(['require', id]);
  if (id === 60867) return providerExport;
  return {id};
};
baseRequire.d = () => {};
baseRequire.r = () => {};
baseRequire.n = value => value;

let registered;
if (scenario === 'direct') {
  context.webpackChunkdouyin_creator_data.push([[1], {
    97284(module, exports, require) {
      const value = require(60867);
      calls.push(['factory', value === providerExport]);
    },
    11111() { throw new Error('unrelated module executed'); }
  }]);
  registered = context.webpackChunkdouyin_creator_data[0][1][97284];
} else if (scenario === 'webpack-takeover') {
  const chunkLoadingGlobal = context.webpackChunkdouyin_creator_data;
  const parentPush = chunkLoadingGlobal.push.bind(chunkLoadingGlobal);
  const modules = {};
  const webpackJsonpCallback = (parent, data) => {
    const moreModules = data[1];
    for (const id of Object.keys(moreModules)) modules[id] = moreModules[id];
    if (parent) parent(data);
  };
  // This is the relevant Webpack 5 startup shape: the runtime replaces the
  // pre-existing array push before later page chunks arrive.
  chunkLoadingGlobal.push = webpackJsonpCallback.bind(null, parentPush);
  chunkLoadingGlobal.push([[2], {
    97284(module, exports, require) {
      const value = require(60867);
      calls.push(['factory', value === providerExport]);
    },
    11111() { throw new Error('unrelated module executed'); }
  }]);
  registered = modules[97284];
} else {
  throw new Error(`unknown scenario ${scenario}`);
}

if (typeof registered !== 'function') throw new Error('97284 was not registered');
registered({}, {}, baseRequire);
console.log(JSON.stringify({
  hasArray: Array.isArray(context.webpackChunkdouyin_creator_data),
  captured: context.__sparkflowIdentityProviderExport === providerExport,
  calls,
  unrelatedExecuted: calls.some(item => item[0] === 'unrelated')
}));
"""
    completed = subprocess.run(
        [NODE, "-e", program, json.dumps(script), scenario],
        text=True,
        capture_output=True,
        check=False,
        timeout=10,
    )
    assert completed.returncode == 0, completed.stderr
    return json.loads(completed.stdout)


def test_init_script_executes_immediately_and_wraps_only_target_factory():
    result = _run_node(_capture_init_script(), "direct")
    assert result["hasArray"] is True
    assert result["captured"] is True
    assert result["calls"] == [["require", 60867], ["factory", True]]
    assert result["unrelatedExecuted"] is False


def test_hook_survives_webpack_runtime_replacing_chunk_push_before_page_chunk():
    result = _run_node(_capture_init_script(), "webpack-takeover")
    assert result["captured"] is True
    assert result["calls"] == [["require", 60867], ["factory", True]]
    assert result["unrelatedExecuted"] is False


def test_capture_script_never_names_token_fields_or_calls_provider():
    script = _capture_init_script()
    assert "getIdentitySecurityToken" not in script
    assert "identity_security_param" not in script
    assert "real_device_id" not in script
    assert "60867" in script
    assert "97284" in script


class RefreshCapturePage:
    def __init__(self):
        self.script = None
        self.arg = None

    async def evaluate(self, script, arg=None):
        self.script = script
        self.arg = arg
        # A synthetic valid result lets Python finish refresh while retaining
        # the actual browser function source for the Node contract below.
        return {
            "ok": True,
            "source": "official_sdk",
            "nativeUpdated": True,
            "identity_security_param": '{"token":"fixture"}',
            "real_device_id": "1234567890",
        }


def _capture_refresh_script():
    page = RefreshCapturePage()
    gate = identity_security.IdentitySecurityGate(object(), key=b"r" * 32)
    gate.page = page
    asyncio.run(gate.refresh(page, timeout_ms=321))
    assert page.arg == {"timeoutMs": 321}
    return page.script


def _run_refresh_node(script, mode):
    if NODE is None:
        pytest.skip("node is required for the offline JavaScript refresh contract")
    program = r"""
const vm = require('vm');
const refreshSource = JSON.parse(process.argv[1]);
const mode = process.argv[2];
const calls = [];
const value = {
  identity_security_param: '{"token":"synthetic-token"}',
  real_device_id: '9988776655'
};
const makeProvider = label => ({
  instance(options) {
    calls.push([label + '-instance', options && options.aid]);
    return {
      async getIdentitySecurityToken(scene, retry) {
        calls.push([label + '-get', scene && scene.scene, retry]);
        return value;
      }
    };
  }
});
const context = {setTimeout, clearTimeout};
context.globalThis = context;
const sdkHeaders = [];
const sdk = {async updateSendMessageHeaders(headers) {
  sdkHeaders.push(Object.keys(headers).sort());
  calls.push(['native-update', headers.identity_security_aid]);
}};
const root = {Context: {instance: {imSdkService: {imSdkManager: {
  getImSdkInstance() { calls.push(['native-instance']); return sdk; }
}}}}};
context['__VMOK_@pc-im/im:fixture__'] = {
  async get(exposed) {
    calls.push(['remote-get', exposed]);
    return () => root;
  }
};
context.webpackChunkdouyin_creator_data = [];
context.webpackChunkdouyin_creator_data.push = entry => {
  calls.push(['legacy-push']);
  const runtime = entry[2];
  runtime(id => {
    calls.push(['legacy-require', id]);
    if (id !== 80164) throw new Error('unexpected legacy module');
    return {IdentitySecurityToken: makeProvider('legacy')};
  });
};
if (mode === 'modern') context.__sparkflowIdentityProviderExport = {Kp: makeProvider('modern')};
vm.createContext(context);
const refresh = vm.runInContext(`(${refreshSource})`, context, {filename: 'identity-refresh.js'});
refresh({timeoutMs: 1000}).then(result => {
  console.log(JSON.stringify({result, calls,
    globalKeys: Object.keys(context).filter(key => /token|device/i.test(key))}));
}, error => { console.error(error); process.exitCode = 1; });
"""
    completed = subprocess.run(
        [NODE, "-e", program, json.dumps(script), mode],
        text=True,
        capture_output=True,
        check=False,
        timeout=10,
    )
    assert completed.returncode == 0, completed.stderr
    return json.loads(completed.stdout)


def test_refresh_prefers_captured_kp_and_uses_exact_official_retry_call():
    result = _run_refresh_node(_capture_refresh_script(), "modern")
    assert result["result"] == {
        "ok": True,
        "source": "official_sdk",
        "nativeUpdated": True,
        "identity_security_param": '{"token":"synthetic-token"}',
        "real_device_id": "9988776655",
    }
    assert result["calls"] == [
        ["modern-instance", 2906],
        ["modern-get", "im_send_msg", True],
        ["remote-get", "."],
        ["native-instance"],
        ["native-update", "2906"],
    ]
    # Refresh consumes and deletes the provider export. Neither it nor returned
    # raw token/device material remains in page-global state afterward.
    assert result["globalKeys"] == []


def test_refresh_falls_back_only_to_pinned_legacy_module_80164():
    result = _run_refresh_node(_capture_refresh_script(), "legacy")
    assert result["calls"] == [
        ["legacy-push"],
        ["legacy-require", 80164],
        ["legacy-instance", 2906],
        ["legacy-get", "im_send_msg", True],
        ["remote-get", "."],
        ["native-instance"],
        ["native-update", "2906"],
    ]
    assert result["result"]["source"] == "official_sdk"
