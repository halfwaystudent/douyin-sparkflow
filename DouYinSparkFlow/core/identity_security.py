"""Official Creator IM identity-token refresh and a one-attempt send gate.

Raw identity material is held only by this object for the lifetime of one
browser attempt.  Public snapshots expose booleans/counters only.
"""
from __future__ import annotations

import asyncio
import json
from urllib.parse import urlsplit

from core.im_request import identity_security_fingerprint

SEND_PATH = "/v1/message/send"


class IdentitySecurityError(RuntimeError):
    category = "identity_security_unavailable"

    def __init__(self, reason, *, verification=False):
        self.reason = str(reason or self.category)
        self.verification = bool(verification)
        if self.verification:
            self.category = "identity_verification_required"
        super().__init__(self.reason)


def _strict_token_response(data):
    if not isinstance(data, dict):
        raise IdentitySecurityError("identity_refresh_rejected")
    if data.get("source") != "official_sdk":
        raise IdentitySecurityError("identity_provider_unavailable")
    token_header = data.get("identity_security_param")
    device = data.get("real_device_id")
    if not isinstance(token_header, str) or not token_header or len(token_header.encode("utf-8")) > 8192:
        raise IdentitySecurityError("identity_refresh_missing_token")
    try:
        pairs = json.loads(token_header, object_pairs_hook=lambda value: value)
    except (ValueError, TypeError, RecursionError) as exc:
        raise IdentitySecurityError("identity_refresh_invalid_token") from exc
    if not isinstance(pairs, list) or len(pairs) != 1 or pairs[0][0] != "token":
        raise IdentitySecurityError("identity_refresh_invalid_token")
    token = pairs[0][1]
    if not isinstance(token, str) or not token or len(token.encode("utf-8")) > 8192:
        raise IdentitySecurityError("identity_refresh_invalid_token")
    device = str(device or "")
    if not device or not device.isdecimal() or len(device) > 64:
        raise IdentitySecurityError("identity_refresh_missing_device")
    return token, device


def _fingerprint_values(token, device, key):
    from core.im_request import _alias
    return {
        "tokenHmac": _alias(key, "identity-token", token),
        "deviceHmac": _alias(key, "identity-device", device),
    }


class IdentitySecurityGate:
    """Refresh official credentials, then admit exactly one matching POST."""

    def __init__(self, context, *, key):
        if not isinstance(key, (bytes, bytearray)) or len(key) < 16:
            raise ValueError("identity gate requires an in-memory HMAC key")
        self.context = context
        self.key = bytes(key)
        self.page = None
        self.expected = None
        self._headers = None
        self._native_ready = False
        self.installed = False
        self.closed = False
        self.armed = False
        self.claimed = False
        self.spent = False
        self.refresh_count = 0
        self.send_count = 0
        self.blocked_count = 0
        # Safe metadata proving the continued protobuf contained all three
        # canonical identity entries and matched the just-refreshed HMACs.
        self.injected_valid = False
        self.native_updated = False
        self.last_reason = "not_refreshed"
        self._lock = asyncio.Lock()
        self._route = self._handle_send

    async def install(self, page):
        if self.installed:
            return
        self.page = page
        # The live SaaS runtime loads its official provider through module 97284
        # in douyin_creator_data. Capture only that module's explicit require(60867)
        # dependency while webpack executes it normally; no module discovery or
        # token material is placed in page globals. This runs before navigation.
        await page.add_init_script("""(() => {
          const install = () => {
            // Current chat chunk still uses the douyin_creator_data chunk
            // namespace, but provider module ids changed from legacy 80164 to
            // 97284 -> require(60867). Intercept this exact modern edge.
            const current = globalThis.webpackChunkdouyin_creator_data;
            const chunks = Array.isArray(current) ? current : [];
            if (!Array.isArray(current)) globalThis.webpackChunkdouyin_creator_data = chunks;
            if (chunks.__sparkflowIdentityCaptureInstalled) return;
            Object.defineProperty(chunks, '__sparkflowIdentityCaptureInstalled', {
              value: true, configurable: true
            });
            const wrapEntries = entries => {
              for (const entry of entries) {
                const modules = entry && entry[1];
                if (!modules || typeof modules[97284] !== 'function' ||
                    modules[97284].__sparkflowIdentityWrapped) continue;
                const originalFactory = modules[97284];
                const wrapped = function(module, exports, require) {
                  const captureRequire = function(id) {
                    const value = require(id);
                    if (id === 60867 && value && value.Kp &&
                        typeof value.Kp.instance === 'function') {
                      globalThis.__sparkflowIdentityProviderExport = value;
                    }
                    return value;
                  };
                  try { Object.setPrototypeOf(captureRequire, require); } catch (_) {}
                  for (const key of Reflect.ownKeys(require)) {
                    try { captureRequire[key] = require[key]; } catch (_) {}
                  }
                  return originalFactory.call(this, module, exports, captureRequire);
                };
                Object.defineProperty(wrapped, '__sparkflowIdentityWrapped', {value: true});
                modules[97284] = wrapped;
              }
              return entries;
            };
            // Webpack replaces chunkArray.push while bootstrapping. Keep an
            // accessor in front of every assigned delegate so module factories
            // are wrapped before webpack registers them, not after callback.
            const rawPush = (...entries) => Array.prototype.push.apply(chunks, entries);
            let delegate = rawPush;
            let dispatching = false;
            const front = (...entries) => {
              wrapEntries(entries);
              // Webpack's assigned callback calls the parent push it captured
              // before assignment. That parent is this front function; on the
              // nested call store raw data instead of recursing into callback.
              if (dispatching) return rawPush(...entries);
              dispatching = true;
              try { return delegate(...entries); }
              finally { dispatching = false; }
            };
            Object.defineProperty(chunks, 'push', {
              configurable: true,
              get: () => front,
              set: value => {
                if (typeof value !== 'function' || value === front) return;
                delegate = (...entries) => value.apply(chunks, entries);
              },
            });
          };
          install();
        })()""")
        # A page route is deliberately scoped to this sender page. Sender
        # contexts disable service workers so the route owns the actual POST.
        await page.route("**/v1/message/send**", self._route)
        self.closed = False
        self.installed = True

    async def _erase_page_state(self):
        if self.page is None:
            return
        try:
            await self.page.evaluate("""() => {
              try { delete globalThis.__sparkflowIdentityPending; } catch (_) {}
              try { delete globalThis.__sparkflowIdentityProviderExport; } catch (_) {}
            }""")
        except Exception:
            pass

    async def close(self):
        self.closed = True
        self.armed = False
        self._headers = None
        self._native_ready = False
        self.expected = None
        await self._erase_page_state()
        if self.installed:
            try:
                await self.page.unroute("**/v1/message/send**", self._route)
            finally:
                self.installed = False

    async def refresh(self, page, *, timeout_ms=15000):
        """Call the page's loaded official token provider with ``isRetry=true``."""
        if page is not self.page:
            raise IdentitySecurityError("identity_page_mismatch")
        self.armed = False
        self.claimed = False
        self.spent = False
        self.expected = None
        self._headers = None
        self._native_ready = False
        self.send_count = 0
        self.blocked_count = 0
        self.injected_valid = False
        self.native_updated = False
        self.refresh_count += 1
        self.last_reason = "refresh_pending"
        result = await page.evaluate(
            """async ({timeoutMs}) => {
              const timeout = Symbol('timeout');
              const timer = new Promise(resolve => setTimeout(() => resolve(timeout), timeoutMs));
              let req = null;
              try {
                // Current SaaS: install() captured the official dependency while
                // module 97284 initialized. Legacy Creator: use pinned 80164.
                // The live SDK path below was confirmed on the current SaaS page:
                // remote.get('.') factory -> Context.instance -> imSdkService ->
                // imSdkManager.getImSdkInstance().updateSendMessageHeaders().
                let exp = globalThis.__sparkflowIdentityProviderExport || null;
                if (!exp) {
                  const chunk = globalThis.webpackChunkdouyin_creator_data;
                  if (!Array.isArray(chunk)) return {ok:false, error:'provider_unavailable'};
                  chunk.push([[`sparkflow-token-${Date.now()}`], {}, r => { req = r; }]);
                  if (!req || typeof req !== 'function') return {ok:false, error:'provider_unavailable'};
                  try { exp = req(80164); } catch (_) {
                    return {ok:false, error:'provider_unavailable'};
                  }
                }
                const candidates = [...new Set([
                  exp && exp.Kp,
                  exp && exp.IdentitySecurityToken,
                  exp && exp.default && exp.default.IdentitySecurityToken,
                  exp && exp.default,
                ].filter(value => value && typeof value.instance === 'function'))];
                if (candidates.length !== 1) return {ok:false, error:'provider_not_unique'};
                const provider = candidates[0].instance({aid: 2906});
                if (!provider || typeof provider.getIdentitySecurityToken !== 'function') {
                  return {ok:false, error:'provider_invalid'};
                }
                const value = await Promise.race([
                  provider.getIdentitySecurityToken({scene:'im_send_msg'}, true), timer
                ]);
                if (value === timeout) return {ok:false, error:'timeout'};
                const tokenHeader = value && value.identity_security_param;
                const deviceId = String(value && value.real_device_id || '');
                let tokenObject = null;
                try { tokenObject = JSON.parse(tokenHeader); } catch (_) {}
                if (typeof tokenHeader !== 'string' || !tokenHeader ||
                    !tokenObject || Array.isArray(tokenObject) ||
                    Object.keys(tokenObject).length !== 1 ||
                    typeof tokenObject.token !== 'string' || !tokenObject.token ||
                    !/^\\d{1,64}$/.test(deviceId)) {
                  return {ok:false, error:'provider_invalid_result'};
                }
                // Resolve the exact live SaaS-owned IM SDK instance and use its
                // official header update path before Enter. No constructor hook,
                // module scan, or route-time body mutation is involved.
                const remoteKeys = Object.keys(globalThis).filter(key =>
                  key.startsWith('__VMOK_@pc-im/im:') &&
                  globalThis[key] && typeof globalThis[key].get === 'function');
                if (remoteKeys.length !== 1) return {ok:false, error:'im_remote_not_unique'};
                const factory = await globalThis[remoteKeys[0]].get('.');
                if (typeof factory !== 'function') return {ok:false, error:'im_factory_unavailable'};
                const root = factory();
                const context = root && root.Context && root.Context.instance;
                if (!context) return {ok:false, error:'im_context_unavailable'};
                const manager = context.imSdkService && context.imSdkService.imSdkManager;
                if (!manager || typeof manager.getImSdkInstance !== 'function') {
                  return {ok:false, error:'im_manager_unavailable'};
                }
                const sdk = manager.getImSdkInstance();
                if (!sdk) return {ok:false, error:'im_instance_unavailable'};
                if (typeof sdk.updateSendMessageHeaders !== 'function') {
                  return {ok:false, error:'im_update_unavailable'};
                }
                await sdk.updateSendMessageHeaders({
                  identity_security_token: tokenHeader,
                  identity_security_device_id: deviceId,
                  identity_security_aid: '2906',
                });
                return {ok:true, source:'official_sdk', nativeUpdated:true,
                  identity_security_param: tokenHeader, real_device_id: deviceId};
              } catch (error) {
                const data = error && error.data || {};
                return {ok:false,
                  verify:Boolean(data.need_verify), zti:Boolean(data.is_zti_timeout_error),
                  error:data.need_verify ? 'verification_required' :
                        data.is_zti_timeout_error ? 'zti_timeout' : 'provider_failed'};
              }
            }""",
            {"timeoutMs": int(timeout_ms)},
        )
        if not isinstance(result, dict):
            raise IdentitySecurityError("identity_refresh_invalid_response")
        if result.get("verify"):
            self.last_reason = "identity_verification_required"
            raise IdentitySecurityError(self.last_reason, verification=True)
        if result.get("zti"):
            self.last_reason = "identity_zti_timeout"
            raise IdentitySecurityError(self.last_reason)
        if not result.get("ok"):
            self.last_reason = "identity_refresh_" + str(result.get("error") or "failed")
            raise IdentitySecurityError(self.last_reason)
        token, device = _strict_token_response(result)
        if result.get("nativeUpdated") is not True:
            self.last_reason = "identity_native_update_missing"
            raise IdentitySecurityError(self.last_reason)
        self.native_updated = True
        self.expected = _fingerprint_values(token, device, self.key)
        # The browser SDK now owns its private header copy. Python retains only
        # keyed fingerprints and a readiness bit; raw identity material is dropped
        # immediately rather than waiting until the request callback.
        self._headers = None
        self._native_ready = True
        token = None
        device = None
        self.last_reason = "refreshed"
        return {"ok": True, "tokenPresent": True, "deviceShape": "decimal", "aid": "2906"}

    def arm(self):
        if self.closed or not self.expected or not self._native_ready:
            raise IdentitySecurityError("identity_gate_not_refreshed")
        self.armed = True
        self.claimed = False
        self.spent = False
        self.last_reason = "armed"

    async def _handle_send(self, route):
        request = route.request
        # Page routing already scopes ownership; method/URL still fail closed.
        if str(request.method).upper() != "POST":
            await route.fallback()
            return
        parts = urlsplit(str(request.url or ""))
        if parts.hostname != "imapi.douyin.com" or parts.path.rstrip("/") != SEND_PATH:
            await route.fallback()
            return
        async with self._lock:
            self.send_count += 1
            if self.closed:
                self.blocked_count += 1
                self.last_reason = "send_after_gate_close"
                await route.abort()
                return
            if self.spent or self.claimed:
                self.blocked_count += 1
                self.last_reason = "duplicate_send_request"
                await route.abort()
                return
            if not self.armed:
                self.blocked_count += 1
                self.last_reason = "send_while_gate_closed"
                await route.abort()
                return
            self.claimed = True
            raw = request.post_data_buffer
            try:
                # The SDK must have serialized the headers itself. Inspect the
                # exact outgoing body and pass it through byte-for-byte unchanged.
                fingerprint = identity_security_fingerprint(raw, self.key)
                matches = (
                    fingerprint.get("valid") is True
                    and self.expected is not None
                    and fingerprint.get("tokenHmac") == self.expected.get("tokenHmac")
                    and fingerprint.get("deviceHmac") == self.expected.get("deviceHmac")
                )
                if not matches:
                    self.blocked_count += 1
                    self.last_reason = str(fingerprint.get("reason") or "identity_headers_mismatch")
                    # The first owned POST consumes this attempt even when its
                    # native headers mismatch. A second POST from the same Enter
                    # must never become an implicit retry.
                    self.claimed = False
                    self.armed = False
                    self.spent = True
                    self._native_ready = False
                    await route.abort()
                    return
                # Safe metadata only: raw token/device/request bytes stay local.
                self.injected_valid = True
                # CLAIMED is visible before yielding to the network. A concurrent
                # callback therefore always takes the duplicate abort path.
                await route.continue_()
            except Exception:
                self.armed = False
                self.last_reason = "send_outcome_unknown"
                raise
            else:
                self.spent = True
                self.claimed = False
                self.armed = False
                self._headers = None
                self._native_ready = False
                self.last_reason = "continued_once"

    def snapshot(self):
        return {
            "installed": self.installed,
            "closed": self.closed,
            "refreshed": self.expected is not None,
            "armed": self.armed,
            "claimed": self.claimed,
            "spent": self.spent,
            "refreshCount": self.refresh_count,
            "sendCount": self.send_count,
            "blockedCount": self.blocked_count,
            "injectedValid": self.injected_valid,
            "nativeUpdated": self.native_updated,
            "reason": self.last_reason,
        }
