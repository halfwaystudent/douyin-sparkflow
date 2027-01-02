"""Lease-bound interaction with the login page, without desktop or shell access."""

import asyncio
import base64
import hmac
import math
import re
from urllib.error import URLError
from urllib.parse import urlsplit, urlunsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener


LOGIN_DOMAINS = (
    "douyin.com", "douyinstatic.com", "douyinpic.com", "pstatp.com",
    "bytegoofy.com", "bytetos.com", "byted-static.com", "ibytedapm.com",
    "bytednsdoc.com", "bytedance.com", "snssdk.com", "zijieapi.com",
    "yhgfb-cn-static.com", "bytetcc.com", "byteimg.com",
)
SAFE_KEYS = {"Enter", "Backspace", "Delete", "Escape", "ArrowLeft", "ArrowRight",
             "ArrowUp", "ArrowDown", "Home", "End", "Control+A"}


class InteractionError(RuntimeError):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def allowed_login_url(url, *, resource=False):
    try:
        parsed = urlsplit(str(url))
        if resource and parsed.scheme in {"data", "blob"}:
            return True
        host = parsed.hostname or ""
        return (
            parsed.scheme == "https" and parsed.port in {None, 443}
            and not parsed.username and not parsed.password
            and any(host == suffix or host.endswith("." + suffix) for suffix in LOGIN_DOMAINS)
        )
    except ValueError:
        return False


# The main-site message panel loads JS/CSS from a separate public CDN.
# Limit the exception to observed static asset paths and resource types.
_PCIM_CDN = 'lf3-social.iesdouyin.com'
_PCIM_ASSET_PATH = re.compile(
    r'/obj/douyin-social-cdn/pcim/(?:static/(?:js|css)/(?:async/)?)?[A-Za-z0-9._-]+\.(?:js|css)'
)


def allowed_pcim_asset(url, *, method, resource_type, initiator_url, redirect=False):
    if redirect or method != 'GET' or resource_type not in {'script', 'stylesheet'}:
        return False
    try:
        target = urlsplit(url)
        initiator = urlsplit(initiator_url)
        return bool(
            target.scheme == 'https' and target.hostname == _PCIM_CDN
            and target.port in {None, 443} and not target.username and not target.password
            and '..' not in target.path and _PCIM_ASSET_PATH.fullmatch(target.path)
            and target.path.endswith('.js' if resource_type == 'script' else '.css')
            and initiator.scheme == 'https' and initiator.hostname == 'www.douyin.com'
            and initiator.port in {None, 443} and not initiator.username and not initiator.password
        )
    except (TypeError, ValueError):
        return False


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _get_pcim_asset(url, *, resource_type):
    # Use a separate, cookieless client: BrowserContext requests automatically
    # share cookies and could accept Set-Cookie even when fulfillment strips it.
    opener = build_opener(ProxyHandler({}), _NoRedirect())
    limit = 8 * 1024 * 1024
    try:
        req = Request(url, headers={'Accept-Encoding': 'identity', 'Origin': 'https://www.douyin.com'})
        with opener.open(req, timeout=6) as response:
            mime = response.headers.get_content_type()
            permitted = ({'application/javascript', 'text/javascript', 'application/x-javascript'}
                         if resource_type == 'script' else {'text/css'})
            if response.status != 200 or mime not in permitted or response.headers.get('Content-Encoding', 'identity').lower() != 'identity':
                return None
            data = response.read(limit + 1)
            if len(data) > limit:
                return None
            return mime, data
    except (URLError, OSError, ValueError):
        return None


def _number(value, low, high):
    if isinstance(value, bool) or not isinstance(value, (float, int)):
        raise InteractionError("无效的操作坐标")
    if not math.isfinite(value) or not low <= value <= high:
        raise InteractionError("操作坐标超出登录窗口")
    return value


class LoginInteraction:
    def __init__(self):
        self.phone_filled = False
        self.token = ""
        self.context = None

    def clear(self):
        self.token = ""
        self.context = None

    def owns(self, token):
        return bool(isinstance(token, str) and token.isascii() and 16 <= len(token) <= 128
                    and self.token and hmac.compare_digest(token, self.token))

    async def bind(self, context, token):
        if not isinstance(token, str) or not token.isascii() or not 16 <= len(token) <= 128:
            self.clear()
            raise InteractionError("登录工作区凭据无效", 423)
        if self.context is not context:
            async def guard(route):
                request = route.request
                try:
                    main_navigation = request.is_navigation_request() and request.frame.parent_frame is None
                except Exception:
                    main_navigation = True
                if allowed_login_url(request.url, resource=not main_navigation):
                    await route.fallback()
                    return
                if not main_navigation:
                    try:
                        candidate = allowed_pcim_asset(
                            request.url, method=request.method, resource_type=request.resource_type,
                            initiator_url=request.frame.url, redirect=request.redirected_from is not None,
                        )
                    except Exception:  # no attributable frame; fail closed
                        candidate = False
                    if candidate:
                        url = urlunsplit(('https', _PCIM_CDN, urlsplit(request.url).path, '', ''))
                        asset = await asyncio.to_thread(_get_pcim_asset, url, resource_type=request.resource_type)
                        if asset is not None:
                            mime, data = asset
                            await route.fulfill(status=200, body=data, headers={
                                'Content-Type': mime, 'X-Content-Type-Options': 'nosniff',
                                'Access-Control-Allow-Origin': 'https://www.douyin.com',
                            })
                            return
                await route.abort()

            await context.route("**/*", guard)
            async def websocket_guard(route):
                url = route.url
                if url.startswith("wss://") and allowed_login_url("https://" + url[6:]):
                    route.connect_to_server()
                else:
                    await route.close(code=1008, reason="Login network policy")

            await context.route_web_socket("**/*", websocket_guard)
            # Intercepting file choosers prevents native file dialogs. There is
            # deliberately no file-selection or download API in this interface.
            def page_created(page):
                page.on("filechooser", lambda chooser: None)
                page.on("dialog", lambda dialog: asyncio.create_task(dialog.dismiss()))

            for page in context.pages:
                page_created(page)
            context.on("page", page_created)
        self.context = context
        if not self.owns(token):
            self.phone_filled = False
        self.token = token

    def check(self, token, page):
        if not self.owns(token) or not page or page.is_closed() or page.context is not self.context:
            raise InteractionError("登录工作区已释放，请重新申请", 423)
        if not allowed_login_url(page.url):
            raise InteractionError("当前页面不在允许的登录范围内，请重新打开登录工作区", 409)

    async def _capture_viewport(self, page):
        # A busy renderer can stall even a fonts.status read. Capture Chromium's
        # painted viewport without running page scripts or waiting for web fonts.
        session = await page.context.new_cdp_session(page)
        try:
            frame = await session.send("Page.captureScreenshot", {
                "format": "jpeg", "quality": 70, "captureBeyondViewport": False,
            })
            return base64.b64decode(frame["data"])
        finally:
            await session.detach()

    async def screenshot(self, token, page):
        self.check(token, page)
        data = await asyncio.wait_for(self._capture_viewport(page), 6)
        self.check(token, page)
        if len(data) > 3 * 1024 * 1024:
            raise InteractionError("登录窗口画面过大，请稍后重试", 503)
        return data

    async def _editable(self, page):
        for frame in page.frames:
            if allowed_login_url(frame.url) and await frame.evaluate("""() => {
                const el = document.activeElement;
                return document.hasFocus() && el && (el.isContentEditable ||
                    (el.matches('input,textarea') && !el.disabled && !el.readOnly &&
                     ['text','password','tel','email','number','search','url','textarea'].includes(el.type)));
            }"""):
                return True
        return False

    async def _qr_verification(self, token, page, action):
        phone = action.get("phone", "")
        if set(action) - {"type", "phone"} or ("phone" in action and (
            not isinstance(phone, str) or not re.fullmatch(r"1[3-9][0-9]{9}", phone)
        )):
            raise InteractionError("请填写 11 位手机号")
        result = {"verification": False, "filled": False}
        if self.phone_filled:
            return result
        # An ordinary SMS login form also has a phone field. Require an
        # explicit verification prompt in the same visible dialog or form.
        find_field = """() => {
            if (location.protocol !== 'https:' || !/(^|[.])douyin[.]com$/.test(location.hostname)) return null;
            const matches = [...document.querySelectorAll('input')].filter(el => {
                if (!['tel','text','number'].includes(el.type) || el.disabled || el.readOnly ||
                    !el.checkVisibility({opacityProperty:true,visibilityProperty:true}) || !el.getClientRects().length) return false;
                const label = [el.placeholder,el.getAttribute('aria-label'),el.autocomplete].join(' ');
                if (!/手机号|手机号码|^ *tel$/.test(label) || /验证码|后四位|尾号/.test(label)) return false;
                const box = el.closest('[role=dialog],dialog,[aria-modal=true],[class*=modal],[class*=dialog]') || el.closest('form');
                const text = box?.innerText || '';
                if (/验证码登录|密码登录|扫码登录/.test(text)) return false;
                const rect = el.getBoundingClientRect();
                if (!el.contains(document.elementFromPoint(rect.x + rect.width / 2, rect.y + rect.height / 2))) return false;
                return /安全验证|身份验证|二次验证|验证身份|验证绑定手机号|扫码成功.{0,12}验证/.test(text)
                    && !/注册账号|换绑手机号|找回密码|重置密码/.test(text);
            });
            return matches.length === 1 && !matches[0].value ? matches[0] : null;
        }"""
        targets = []
        for frame in page.frames:
            if not allowed_login_url(frame.url):
                continue
            host = urlsplit(frame.url).hostname or ""
            if host != "douyin.com" and not host.endswith(".douyin.com"):
                continue
            if frame.parent_frame and not await (await frame.frame_element()).is_visible():
                continue
            if await frame.evaluate("() => Boolean((" + find_field + ")())"):
                targets.append(frame)
        self.check(token, page)
        if len(targets) != 1:
            return result
        result["verification"] = True
        if phone:
            # Recheck and dispatch a single input event atomically. Never
            # click, request SMS, submit the form or retain the number.
            self.phone_filled = True
            result["filled"] = await targets[0].evaluate("""phone => {
                const input = (""" + find_field + """)();
                if (!input) return false;
                Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set.call(input, phone);
                input.dispatchEvent(new Event('input', {bubbles:true}));
                return input.value === phone;
            }""", phone)
        return result

    async def act(self, token, page, action):
        self.check(token, page)
        if not isinstance(action, dict):
            raise InteractionError("无效的登录操作")
        kind = action.get("type")
        result = {}
        if kind == "qr_verification":
            result = await self._qr_verification(token, page, action)
        elif kind == "pointer":
            if set(action) - {"type", "phase", "x", "y"} or action.get("phase") not in {"down", "move", "up"}:
                raise InteractionError("无效的鼠标操作")
            viewport = page.viewport_size or {"width": 1600, "height": 1000}
            x = _number(action.get("x"), 0, viewport["width"] - 1)
            y = _number(action.get("y"), 0, viewport["height"] - 1)
            await page.mouse.move(x, y)
            if action["phase"] == "down":
                await page.mouse.down(button="left")
            elif action["phase"] == "up":
                await page.mouse.up(button="left")
                result["editable"] = await self._editable(page)
        elif kind in {"text", "key"}:
            if not await page.evaluate("document.hasFocus()"):
                raise InteractionError("请先点击登录窗口中的输入框")
            if kind == "text":
                text = action.get("text")
                if set(action) - {"type", "text"} or not isinstance(text, str) or not 1 <= len(text) <= 1024 or "\x00" in text:
                    raise InteractionError("输入内容无效或过长")
                if not await self._editable(page):
                    raise InteractionError("请先点击登录页里的输入框")
                self.check(token, page)
                await page.keyboard.insert_text(text)
            else:
                if set(action) - {"type", "key"} or action.get("key") not in SAFE_KEYS:
                    raise InteractionError("不支持这个按键")
                await page.keyboard.press(action["key"])
        elif kind == "wheel":
            if set(action) - {"type", "dy"}:
                raise InteractionError("无效的滚动操作")
            await page.mouse.wheel(0, _number(action.get("dy"), -800, 800))
        else:
            raise InteractionError("不支持这个登录操作")
        self.check(token, page)
        return result
