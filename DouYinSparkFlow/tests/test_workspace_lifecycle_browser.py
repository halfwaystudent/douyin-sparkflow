"""Offline login-workspace lifecycle and page-interaction regressions."""

from pathlib import Path
import unittest

from playwright.async_api import async_playwright

STATIC = Path(__file__).resolve().parents[1] / "webui/static"
TICKET = "ticket-" + "a" * 32
OTHER_TICKET = "ticket-" + "b" * 32

SHELL = '''<div id="login-desktop-runtime-state"></div><p id="login-desktop-status-text"></p>
<button class="login-desktop-open">添加新账号</button><button class="login-desktop-save">保存</button><button class="login-desktop-close">关闭</button>
<section id="interactive-login-section" data-v4-login><div id="login-desktop-controls" data-csrf-token="fixture">
<button data-inline-start>启动登录浏览器</button><p data-login-progress></p><ol><li data-login-step="1"></li><li data-login-step="2"></li><li data-login-step="3"></li></ol>
<div class="qr-placeholder"><span>等待申请</span></div><img hidden data-login-qr data-qr-img><p data-login-qr-status data-qr-status></p>
<button data-refresh-login-qr data-v4-refresh><span>刷新</span></button><button hidden data-recover-login-workspace>重新检查</button></div>
<details data-login-interaction><summary>登录窗口</summary><p data-interaction-status></p><div class="interaction-viewport"><img hidden data-interaction-image></div>
<input type="password" data-interaction-keyboard><button data-browser-zoom>放大画面</button><button data-browser-pan hidden>移动画面</button>
<button data-interaction-refresh>更新画面</button></details></section>
<section hidden data-binding-result><h2 data-binding-result-title></h2><p data-binding-result-message></p><p data-save-check-status hidden></p><button data-recheck-login-save hidden>重新检查保存结果</button><a data-binding-next></a><a data-binding-preferences></a></section>'''

MOCK = r'''() => {
  window.visibility = 'visible';
  Object.defineProperty(document, 'visibilityState', {configurable:true,get:()=>visibility});
  window.jsonResponse = (data, init={}) => { const response=Response.json(data,init); response.json=async()=>data; return response; };
  window.events = []; window.pending = {}; window.aborts = []; window.fail = {}; window.loggedIn = false;
  window.serverWorkspace = {state:'closed',active:false,ticket:''};
  window.activeWorkspace = {state:'active',active:true,ticket:'ticket-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa',remaining_seconds:180};
  window.screenBlob = () => {
    const data = atob('iVBORw0KGgoAAAANSUhEUgAAAAoAAAAKCAIAAAACUFjqAAAAFElEQVR4nGP8z4APMOGVHbHSAEEsAROxCnMTAAAAAElFTkSuQmCC');
    return new Blob([Uint8Array.from(data, c=>c.charCodeAt(0))],{type:'image/png'});
  };
  window.reply = (url) => {
    if (url.includes('/interaction/screen') || url === '/login-desktop/qr') return new Response(screenBlob());
    if (url.endsWith('/interaction/action')) return jsonResponse({ok:true,editable:true});
    if (url === '/login-desktop/open') serverWorkspace = {...activeWorkspace};
    if (url === '/login-desktop/close') serverWorkspace = {state:'closed',active:false,ticket:''};
    if (url === '/login-desktop/qr/refresh') return jsonResponse({ok:true});
    if (url === '/login-desktop/save') return jsonResponse({ok:true,account:{account_ref:'a1',unique_id:'111',username:'Alice'},workspace:{state:'closed',active:false,ticket:''},verification:'pending'});
    return jsonResponse({ok:true,workspace:{...serverWorkspace},logged_in:loggedIn,username:loggedIn?'Alice':''});
  };
  window.fetch = (url, options={}) => {
    url = String(url);
    const record = {url,method:options.method||'GET',ticket:options.body?.get('ticket'),action:options.body?.get('action'),requestId:options.body?.get('request_id'),asyncSave:options.body?.get('async_save'),confirmation:options.body?.get('confirm_identity'),mergeWith:options.body?.get('merge_with'),headerTicket:options.headers?.['X-SparkFlow-Workspace'],at:Date.now()};
    events.push(record);
    const key = Object.keys(pending).find(part=>url.includes(part));
    if (key) return new Promise((resolve,reject) => {
      pending[key].push({record,resolve,reject});
      options.signal?.addEventListener('abort',()=>{
        aborts.push(record);
        if (!window.ignoreAbort) reject(new DOMException('aborted','AbortError'));
      },{once:true});
    });
    const failure = Object.keys(fail).find(part=>url.includes(part));
    if (failure) return Promise.resolve(jsonResponse({error:'fixture failure'}, {status:fail[failure]}));
    return Promise.resolve(reply(url));
  };
  Object.defineProperty(navigator,'sendBeacon',{configurable:true,value:(url,form)=>{
    events.push({url,method:'BEACON',ticket:form.get('ticket'),csrf:form.get('csrf_token'),at:Date.now()});
    if (serverWorkspace.ticket === form.get('ticket')) serverWorkspace={state:'closed',active:false,ticket:''};
    return true;
  }});
  window.changeVisibility = value => { visibility=value; document.dispatchEvent(new Event('visibilitychange')); };
  window.setTicket = value => { const root=document.getElementById('login-desktop-controls'); root.dataset.workspaceTicket=value;root.dataset.workspaceActive=value?'1':'0'; };
}'''


class WorkspaceLifecycleBrowserTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.runtime = await async_playwright().start()
        self.browser = await self.runtime.chromium.launch()
        self.page = await self.browser.new_page(viewport={"width": 390, "height": 844})
        await self.page.clock.install()
        # Installed clocks otherwise advance during real driver/setup awaits,
        # making exact heartbeat boundaries dependent on host load.
        await self.page.clock.pause_at(await self.page.evaluate("Date.now() + 100"))
        await self.page.set_content(SHELL)
        await self.page.evaluate(MOCK)
        self.errors = []
        self.page.on("pageerror", lambda error: self.errors.append(str(error)))

    async def asyncTearDown(self):
        await self.browser.close()
        await self.runtime.stop()
        self.assertEqual([], self.errors)

    async def app(self):
        await self.page.add_script_tag(path=str(STATIC / "app.js"))
        await self.page.add_script_tag(path=str(STATIC / "login-workspace-v4.js"))

    async def interaction(self):
        await self.page.add_script_tag(path=str(STATIC / "login-interaction.js"))

    async def open(self, *, logged_in=False):
        await self.page.evaluate("value => { loggedIn = value; }", logged_in)
        await self.page.locator("[data-inline-start]").click()
        await self.page.wait_for_function("document.getElementById('login-desktop-controls').dataset.workspaceActive === '1'")

        if logged_in:
            await self.page.clock.run_for(150)
            await self.page.locator(".login-desktop-save").wait_for(state="visible")

    async def calls(self, contains):
        return await self.page.evaluate("part=>events.filter(item=>item.url.includes(part))", contains)

    async def start_hidden_save(self):
        # The current UI saves through the workspace and polls a receipt.
        await self.page.evaluate("""() => {
          const original = reply;
          window.reply = url => url === '/login-desktop/save'
            ? jsonResponse({ok:true,state:'running'}, {status:202}) : original(url);
          pending['/login-desktop/save/status?'] = [];
          window.ignoreAbort = true;
        }""")
        await self.app()
        await self.open(logged_in=True)
        await self.page.locator(".login-desktop-save").click()
        await self.page.wait_for_function("pending['/login-desktop/save/status?'].length === 1")
        await self.page.evaluate("changeVisibility('hidden')")

    async def finish_hidden_save(self, state):
        await self.page.evaluate("""state => {
          pending['/login-desktop/save/status?'].shift().resolve(jsonResponse({
            ok:true, state, result:{ok:false,error:'登录已失效',binding_pending:false}, http_status:400
          }));
        }""", state)

    async def test_idle_and_active_status_checks_are_bounded_and_queue_is_faster(self):
        await self.app()
        await self.page.clock.run_for(60050)
        self.assertEqual(3, len(await self.calls("/workspace-status")))
        await self.open()
        await self.page.clock.run_for(60050)
        self.assertEqual(3, len(await self.calls("/login-desktop/status")))
        self.assertEqual(2, len(await self.calls("/heartbeat")))
        self.assertEqual(1, len(await self.calls("/open")))
        await self.page.locator(".login-desktop-close").click()
        await self.page.evaluate("activeWorkspace={state:'queued',active:false,ticket:activeWorkspace.ticket,position:2}; document.querySelector('.login-desktop-open').disabled=false")
        await self.page.locator(".login-desktop-open").click()
        await self.page.wait_for_function("document.getElementById('login-desktop-runtime-state').textContent.includes('排队中')")
        before = len(await self.calls("/workspace-status"))
        await self.page.clock.run_for(12050)
        self.assertEqual(3, len(await self.calls("/workspace-status")) - before, await self.page.evaluate("events"))

    async def test_hidden_grace_renews_lease_but_stops_frames_and_upstream_status(self):
        await self.app()
        await self.open()
        await self.interaction()
        await self.page.locator("details").evaluate("element=>element.open=true")
        await self.page.clock.run_for(101)
        await self.page.wait_for_function("document.querySelector('[data-interaction-image]').hidden === false")
        await self.page.evaluate("changeVisibility('hidden')")
        screens = len(await self.calls("/interaction/screen"))
        statuses = len(await self.calls("/login-desktop/status"))
        await self.page.clock.run_for(119000)
        self.assertEqual(screens, len(await self.calls("/interaction/screen")))
        self.assertEqual(statuses, len(await self.calls("/login-desktop/status")))
        self.assertEqual(3, len(await self.calls("/heartbeat")))
        self.assertEqual([], await self.calls("/release"))
        await self.page.clock.run_for(1001)
        releases = await self.calls("/release")
        self.assertEqual([(TICKET, "fixture")], [(item["ticket"], item["csrf"]) for item in releases])
        self.assertEqual("", await self.page.locator("#login-desktop-controls").get_attribute("data-workspace-ticket"))
        await self.page.evaluate("changeVisibility('visible')")
        await self.page.clock.run_for(201)
        self.assertEqual(1, len(await self.calls("/open")))
        self.assertTrue(await self.page.locator("[data-interaction-keyboard]").is_disabled())

    async def test_back_forward_restore_checks_ownership_before_enabling_input(self):
        await self.app()
        await self.open()
        await self.page.evaluate("window.dispatchEvent(new PageTransitionEvent('pagehide',{persisted:true}))")
        self.assertEqual(1, len(await self.calls("/release")))
        await self.page.evaluate("pending['workspace-status']=[];window.dispatchEvent(new PageTransitionEvent('pageshow',{persisted:true}))")
        self.assertEqual("0", await self.page.locator("#login-desktop-controls").get_attribute("data-workspace-active"))
        self.assertEqual(1, await self.page.evaluate("pending['workspace-status'].length"))
        await self.page.evaluate("pending['workspace-status'].shift().resolve(jsonResponse({ok:true,workspace:{state:'closed',active:false,ticket:''}}))")
        await self.page.clock.run_for(201)
        self.assertEqual(1, len(await self.calls("/open")))
        self.assertIn("当前未分配", await self.page.locator("#login-desktop-status-text").inner_text())
        await self.page.evaluate("delete pending['workspace-status']")
        await self.open()
        self.assertEqual(2, len(await self.calls("/open")))

    async def test_slow_status_request_is_single_flight_and_aborted_when_hidden(self):
        await self.page.evaluate("pending['workspace-status']=[]")
        await self.app()
        await self.page.evaluate("document.getElementById('interactive-login-section').dispatchEvent(new Event('toggle'))")
        await self.page.clock.run_for(9999)
        self.assertEqual(1, len(await self.calls("/workspace-status")))
        await self.page.evaluate("changeVisibility('hidden')")
        self.assertEqual(1, len(await self.page.evaluate("aborts")))
        await self.page.clock.run_for(60050)
        self.assertEqual(1, len(await self.calls("/workspace-status")))
        await self.page.evaluate("delete pending['workspace-status'];changeVisibility('visible')")
        await self.page.clock.run_for(201)
        self.assertGreaterEqual(len(await self.calls("/workspace-status")), 2)

    async def test_leaving_queue_releases_only_its_ticket_and_does_not_reacquire(self):
        await self.page.evaluate("()=>{replyOriginal=reply;reply=url=>url==='/login-desktop/open'?jsonResponse({ok:true,state:'queued',workspace:{state:'queued',active:false,ticket:activeWorkspace.ticket,position:3}}):replyOriginal(url)}")
        await self.app()
        await self.page.locator(".login-desktop-open").click()
        await self.page.wait_for_function("document.getElementById('login-desktop-controls').dataset.workspaceTicket === activeWorkspace.ticket")
        await self.page.evaluate("window.dispatchEvent(new PageTransitionEvent('pagehide',{persisted:true}))")
        self.assertEqual([TICKET], [item["ticket"] for item in await self.calls("/release")])
        await self.page.clock.run_for(180000)
        self.assertEqual(1, len(await self.calls("/open")))

    async def test_background_grace_never_releases_an_in_progress_or_uncertain_save(self):
        await self.page.evaluate("() => { const original=reply; window.reply=url=>url.startsWith('/login-desktop/save')?jsonResponse({ok:true,state:'running'}):original(url); }")
        await self.app()
        await self.open(logged_in=True)
        await self.page.locator(".login-desktop-save").click()
        await self.page.evaluate("changeVisibility('hidden')")
        await self.page.clock.run_for(119000)
        self.assertEqual([], await self.calls("/release"))
        await self.page.clock.run_for(2001)
        self.assertEqual([], await self.calls("/release"))
        self.assertIn("正在核对", await self.page.locator("[data-binding-result-title]").inner_text())
        await self.page.clock.run_for(72050)
        self.assertEqual([], await self.calls("/release"))
        self.assertIn("待核对", await self.page.locator("[data-binding-result-title]").inner_text())
        self.assertTrue(await self.page.locator(".login-desktop-save").is_disabled())
        self.assertTrue(await self.page.locator(".login-desktop-open").is_disabled())

    async def test_late_definite_save_failure_releases_an_expired_hidden_grace(self):
        await self.start_hidden_save()
        await self.page.clock.run_for(180050)
        self.assertEqual([], await self.calls("/release"))
        await self.finish_hidden_save('failed')
        await self.page.wait_for_function("document.querySelector('[data-binding-result-message]').textContent.includes('登录已失效')")
        await self.page.clock.run_for(101)
        self.assertEqual([TICKET], [item["ticket"] for item in await self.calls("/release")])
        count = len(await self.calls("/heartbeat"))
        await self.page.clock.run_for(60050)
        self.assertEqual(count, len(await self.calls("/heartbeat")))

    async def test_early_definite_save_failure_keeps_original_hidden_deadline(self):
        await self.start_hidden_save()
        await self.page.clock.run_for(30050)
        await self.finish_hidden_save('failed')
        await self.page.wait_for_function("document.querySelector('[data-binding-result-message]').textContent.includes('登录已失效')")
        await self.page.clock.run_for(89000)
        self.assertEqual([], await self.calls("/release"))
        await self.page.clock.run_for(1100)
        self.assertEqual(1, len(await self.calls("/release")))

    async def test_unknown_save_result_does_not_release_after_hidden_grace(self):
        await self.start_hidden_save()
        await self.page.clock.run_for(180050)
        await self.finish_hidden_save('uncertain')
        await self.page.wait_for_function("document.querySelector('[data-binding-result-title]').textContent.includes('待核对')")
        await self.page.clock.run_for(60050)
        self.assertEqual([], await self.calls("/release"))
        self.assertTrue(await self.page.locator(".login-desktop-save").is_disabled())
        self.assertTrue(await self.page.locator("[data-inline-start]").is_disabled())

    async def test_manual_qr_timeout_restores_button_without_automatic_regeneration(self):
        await self.app()
        await self.open()
        await self.page.clock.run_for(150)
        await self.page.wait_for_function("!document.querySelector('[data-refresh-login-qr]').disabled")
        await self.page.evaluate("pending['/qr/refresh']=[]")
        await self.page.locator("[data-refresh-login-qr]").click()
        await self.page.clock.run_for(95001)
        self.assertEqual(1, len(await self.calls("/qr/refresh")))
        self.assertFalse(await self.page.locator("[data-refresh-login-qr]").is_disabled())
        self.assertIn("超时", await self.page.locator("[data-login-qr-status]").inner_text())
        await self.page.clock.run_for(60050)
        self.assertEqual(1, len(await self.calls("/qr/refresh")))

    async def test_profile_hint_cannot_enable_save_and_login_discards_late_qr(self):
        await self.page.evaluate("""() => {
          const prior = reply;
          window.reply = url => {
            if (url !== '/login-desktop/open') return prior(url);
            serverWorkspace = {...activeWorkspace};
            return jsonResponse({ok:true,workspace:serverWorkspace,
              desktop:{profile_mode:'account',reusable_session:true,logged_in:false}});
          };
          pending['/login-desktop/qr'] = [];
          ignoreAbort = true;
        }""")
        await self.app()
        await self.open()
        await self.page.clock.run_for(501)
        self.assertTrue(await self.page.locator(".login-desktop-save").is_hidden())
        self.assertEqual(1, len(await self.calls("/login-desktop/qr")))
        await self.page.evaluate("loggedIn=true")
        await self.page.clock.run_for(21001)
        self.assertTrue(await self.page.locator(".login-desktop-save").is_visible())
        await self.page.evaluate("pending['/login-desktop/qr'].shift().resolve(new Response(screenBlob()))")
        await self.page.clock.run_for(31001)
        self.assertIsNone(await self.page.locator("[data-qr-img]").get_attribute("src"))
        self.assertEqual(1, len(await self.calls("/login-desktop/qr")))

    async def test_logged_in_hint_survives_countdown_and_heartbeat(self):
        await self.app()
        await self.open()
        await self.page.evaluate("loggedIn=true")
        await self.page.clock.run_for(30001)
        self.assertIn("当前账号为 Alice", await self.page.locator("#login-desktop-status-text").inner_text())
        await self.page.clock.run_for(1001)
        self.assertIn("当前账号为 Alice", await self.page.locator("#login-desktop-status-text").inner_text())

    async def test_interaction_pause_discards_old_response_and_queued_actions(self):
        await self.page.evaluate("setTicket(activeWorkspace.ticket);document.querySelector('details').open=true;pending['/interaction/screen']=[];ignoreAbort=true")
        await self.interaction()
        await self.page.clock.run_for(1)
        await self.page.evaluate("setTicket('ticket-bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb')")
        await self.page.evaluate("pending['/interaction/screen'].shift().resolve(jsonResponse({error:'old lease'}, {status:423}))")
        await self.page.clock.run_for(1)
        self.assertEqual([], await self.calls("/open"))
        await self.page.evaluate("pending['/interaction/screen'].shift().resolve(new Response(screenBlob()));delete pending['/interaction/screen']")
        await self.page.wait_for_function("document.querySelector('[data-interaction-image]').hidden === false")
        await self.page.locator("[data-interaction-image]").click()
        await self.page.wait_for_function("events.filter(e=>e.url.endsWith('/interaction/action')).length === 2")
        await self.page.evaluate("pending['/interaction/action']=[]")
        await self.page.locator("[data-interaction-keyboard]").fill("offline-sample")
        await self.page.locator("[data-interaction-keyboard]").press("Enter")
        await self.page.wait_for_function("pending['/interaction/action'].length === 1")
        await self.page.evaluate("document.querySelector('details').open=false")
        await self.page.wait_for_function("document.querySelector('[data-interaction-keyboard]').value === ''")
        await self.page.evaluate("pending['/interaction/action'].shift().resolve(jsonResponse({ok:true}))")
        await self.page.clock.run_for(10001)
        actions = await self.calls("/interaction/action")
        self.assertEqual(3, len(actions))  # pointer down/up, text, no queued Enter
        self.assertIn("offline-sample", actions[-1]["action"])
        self.assertTrue(await self.page.locator("[data-interaction-image]").is_hidden())

    async def test_interaction_resumes_after_back_forward_and_does_not_poll_closed_panel(self):
        await self.page.evaluate("setTicket(activeWorkspace.ticket)")
        await self.interaction()
        await self.page.clock.run_for(60050)
        self.assertEqual([], await self.calls("/interaction/screen"))
        await self.page.locator("details").evaluate("element=>element.open=true")
        await self.page.clock.run_for(1)
        await self.page.wait_for_function("document.querySelector('[data-interaction-image]').hidden === false")
        await self.page.locator("[data-interaction-keyboard]").fill("one-time-value")
        await self.page.evaluate("window.dispatchEvent(new PageTransitionEvent('pagehide',{persisted:true}))")
        self.assertEqual("", await self.page.locator("[data-interaction-keyboard]").input_value())
        count = len(await self.calls("/interaction/screen"))
        await self.page.clock.run_for(60050)
        self.assertEqual(count, len(await self.calls("/interaction/screen")))
        await self.page.evaluate("window.dispatchEvent(new PageTransitionEvent('pageshow',{persisted:true}))")
        await self.page.clock.run_for(1)
        await self.page.wait_for_function("document.querySelector('[data-interaction-image]').hidden === false")
        self.assertEqual(count + 1, len(await self.calls("/interaction/screen")))

    async def test_interaction_feedback_survives_frames_and_zoom_can_be_reset(self):
        await self.page.evaluate("setTicket(activeWorkspace.ticket);document.querySelector('details').open=true")
        await self.interaction()
        await self.page.clock.run_for(1)
        await self.page.wait_for_function("document.querySelector('[data-interaction-image]').hidden === false")
        await self.page.locator("[data-interaction-image]").click()
        await self.page.wait_for_function("events.filter(e=>e.url.endsWith('/interaction/action')).length === 2")
        await self.page.evaluate("fail['/interaction/action']=503")
        await self.page.locator("[data-interaction-keyboard]").fill("offline-sample")
        await self.page.wait_for_function("document.querySelector('[data-interaction-status]').textContent.includes('fixture failure')")
        await self.page.clock.run_for(3001)
        self.assertIn("fixture failure", await self.page.locator("[data-interaction-status]").inner_text())
        self.assertEqual("", await self.page.locator("[data-interaction-keyboard]").input_value())
        self.assertEqual(3, len(await self.calls("/interaction/action")))
        zoom = self.page.locator("[data-browser-zoom]")
        await zoom.click()
        self.assertEqual("true", await zoom.get_attribute("aria-pressed"))
        await zoom.click()
        self.assertEqual("false", await zoom.get_attribute("aria-pressed"))
