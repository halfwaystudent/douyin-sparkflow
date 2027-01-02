(() => {
  const root = document.getElementById('login-desktop-controls');
  if (!root) return;
  const page = document.querySelector('[data-v4-login]');
  if (!page) return;

  const csrf = root.dataset.csrfToken || '';
  const tabs = [...page.querySelectorAll('[data-login-mode-tab]')];
  const qrPane = page.querySelector('[data-pane="qr"]');
  const screenPane = page.querySelector('[data-pane="screen"]');
  const interaction = page.querySelector('[data-login-interaction]');
  const qrImg = page.querySelector('[data-qr-img]');
  const qrStatus = page.querySelector('[data-qr-status]');
  const refreshBtn = page.querySelector('[data-v4-refresh]');
  const refreshLabel = refreshBtn?.querySelector('span') || refreshBtn;
  const openPortBtn = page.querySelector('[data-v4-open-8789]');

  let mode = 'qr';
  let qrAbort = null;
  let qrTimer = null;
  let qrObjectUrl = '';
  let qrTicket = '';
  let loggedIn = false;
  let refreshing = null;
  let stopped = false;

  const isActive = () => root.dataset.workspaceActive === '1' && Boolean(root.dataset.workspaceTicket);
  const ticket = () => root.dataset.workspaceTicket || '';
  const loginHint = () => {
    const state = root.dataset.workspaceLogin;
    if (state === 'verification') return '请切换到「完整画面」处理验证或弹窗。';
    return ['logged_in', 'review'].includes(state) ? '请核对账号后手动保存。' : '正在识别账号，请稍候。';
  };
  const qrRedirect = () => {
    loggedIn = true;
    syncWorkspaceUI();
    root.dispatchEvent(new Event('login-qr-redirect'));
  };

  const updateHint = () => {
    const hint = page.querySelector('[data-v4-hint]');
    if (!hint) return;
    hint.textContent = !isActive() ? '先启动登录浏览器，即可扫码或手动操作'
      : mode === 'qr' && loggedIn ? loginHint()
      : mode === 'qr' ? '打开抖音 App「扫一扫」；二维码过期可刷新'
      : '直接点击画面输入框打字，也可拖动完成滑块验证';
  };

  const syncWorkspaceUI = () => {
    const active = !stopped && isActive();
    const nextTicket = active ? ticket() : '';
    if (nextTicket !== qrTicket) {
      stopQrLoop();
      clearQrImage();
      qrTicket = nextTicket;
      loggedIn = false;
    }
    page.classList.toggle('workspace-active', active);
    page.querySelectorAll('[data-when-active]').forEach((el) => { el.hidden = !active; });
    page.querySelectorAll('[data-when-inactive]').forEach((el) => { el.hidden = active; });
    const portLabel = page.querySelector('[data-port-label]');
    if (portLabel) {
      const manualPort = Number(root.dataset.manualPort || 0);
      portLabel.textContent = manualPort ? `HTTPS :${manualPort}` : '与控制台同端口';
    }
    if (!active) stopQrLoop();
    else if (loggedIn) {
      stopQrLoop();
      clearQrImage();
      if (qrStatus) qrStatus.textContent = loginHint();
    } else if (mode === 'qr' && !qrAbort && !refreshing && !qrObjectUrl && qrTimer === null) scheduleQr(200);
    if (refreshBtn) refreshBtn.disabled = !active || Boolean(refreshing) || (loggedIn && mode === 'qr');
    updateHint();
  };

  const setMode = (next) => {
    mode = next;
    tabs.forEach((t) => t.setAttribute('aria-selected', String(t.dataset.loginModeTab === next)));
    if (qrPane) qrPane.hidden = next !== 'qr';
    if (screenPane) screenPane.hidden = next !== 'screen';
    if (interaction) interaction.open = next === 'screen';
    if (refreshLabel) refreshLabel.textContent = next === 'qr' ? '刷新二维码' : '更新画面';
    if (next === 'screen') stopQrLoop();
    else if (isActive()) scheduleQr(300);
    syncWorkspaceUI();
  };
  tabs.forEach((t) => t.addEventListener('click', () => setMode(t.dataset.loginModeTab)));

  function scheduleQr(delay) {
    if (loggedIn) return;
    clearTimeout(qrTimer);
    qrTimer = setTimeout(loadQr, delay);
  }
  function clearQrImage() {
    if (qrObjectUrl) URL.revokeObjectURL(qrObjectUrl);
    qrObjectUrl = '';
    if (qrImg) { qrImg.hidden = true; qrImg.removeAttribute('src'); }
    if (qrStatus) { qrStatus.hidden = false; qrStatus.textContent = '正在读取二维码…'; }
  }
  function stopQrLoop() {
    clearTimeout(qrTimer);
    qrTimer = null;
    if (qrAbort) { qrAbort.abort(); qrAbort = null; }
    if (refreshing) {
      refreshing.abort();
      refreshing = null;
      if (refreshLabel) refreshLabel.textContent = mode === 'qr' ? '刷新二维码' : '更新画面';
    }
  }
  async function loadQr() {
    qrTimer = null;
    if (stopped || qrAbort || refreshing || !isActive() || mode !== 'qr' || document.visibilityState !== 'visible') return;
    const controller = new AbortController();
    qrAbort = controller;
    const requestedTicket = ticket();
    const current = () => qrAbort === controller && isActive() && !loggedIn && requestedTicket === ticket();
    let retryDelay = 3500;
    try {
      const res = await fetch('/login-desktop/qr', {
        credentials: 'same-origin',
        cache: 'no-store',
        headers: { 'X-SparkFlow-Workspace': requestedTicket },
        signal: controller.signal,
      });
      const ctype = res.headers.get('content-type') || '';
      if (ctype.includes('image/png') && res.ok) {
        const blob = await res.blob();
        if (!current()) return;
        const nextUrl = URL.createObjectURL(blob);
        if (qrObjectUrl) URL.revokeObjectURL(qrObjectUrl);
        qrObjectUrl = nextUrl;
        if (qrImg) { qrImg.src = nextUrl; qrImg.hidden = false; }
        if (qrStatus) qrStatus.hidden = true;
        retryDelay = 15000;
      } else {
        const data = await res.json().catch(() => ({}));
        if (!current()) return;
        if (res.ok && (data.logged_in === true || data.state === 'qr_logged_in' || data.state === 'logged_in')) {
          qrRedirect();
          return;
        }
        clearQrImage();
        if (qrStatus) {
          qrStatus.hidden = false;
          qrStatus.textContent = data.message || (data.state === 'starting' ? '二维码正在生成，请稍候…' : data.retryable ? '登录页正在准备二维码…' : '二维码暂不可用，可切换完整画面操作');
        }
        if (data.retry_after) retryDelay = Math.max(2, Math.min(15, Number(data.retry_after))) * 1000;
        if (res.status === 423) { stopQrLoop(); return; }
      }
    } catch (err) {
      if (!current() || err.name === 'AbortError') return;
      if (qrStatus) { qrStatus.hidden = false; qrStatus.textContent = '二维码读取超时，正在自动重试…'; }
      retryDelay = 5000;
    } finally {
      if (qrAbort === controller) qrAbort = null;
    }
    if (!stopped && isActive() && mode === 'qr') scheduleQr(retryDelay);
  }

  refreshBtn?.addEventListener('click', async () => {
    if (!isActive() || refreshing) return;
    if (mode === 'screen') {
      page.querySelector('[data-interaction-refresh]')?.click();
      return;
    }
    stopQrLoop();
    clearQrImage();
    const controller = new AbortController();
    refreshing = controller;
    const deadline = setTimeout(() => controller.abort(), 95000);
    refreshBtn.disabled = true;
    if (refreshLabel) refreshLabel.textContent = '正在刷新…';
    try {
      const form = new FormData();
      form.set('csrf_token', csrf);
      form.set('ticket', ticket());
      const response = await fetch('/login-desktop/qr/refresh', {
        method: 'POST', body: form, credentials: 'same-origin', cache: 'no-store', signal: controller.signal,
      });
      if (refreshing !== controller) return;
      const data = await response.json();
      if (refreshing !== controller) return;
      if (!response.ok || data.ok === false) throw new Error('Refresh failed');
      const result = data.result || data;
      if (result.logged_in === true || result.state === 'logged_in') {
        qrRedirect();
        return;
      }
      if (qrStatus) { qrStatus.hidden = false; qrStatus.textContent = '正在获取新二维码…'; }
      scheduleQr(500);
    } catch {
      if (refreshing !== controller) return;
      if (qrStatus) { qrStatus.hidden = false; qrStatus.textContent = controller.signal.aborted ? '刷新超时，请重试。' : '刷新请求未完成，请再试一次或切换完整画面操作。'; }
      scheduleQr(3000);
    } finally {
      clearTimeout(deadline);
      if (refreshing === controller) {
        refreshing = null;
        refreshBtn.disabled = !isActive();
        if (refreshLabel) refreshLabel.textContent = '刷新二维码';
      }
    }
  });

  openPortBtn?.addEventListener('click', () => {
    const trigger = document.querySelector('[data-browser-open], .login-desktop-open');
    if (trigger) trigger.click();
  });

  page.querySelector('[data-v4-release]')?.addEventListener('click', () => {
    const close = page.querySelector('.login-desktop-close');
    if (close) close.click();
  });

  const observer = new MutationObserver((changes) => {
    if (['logged_in', 'review', 'verification'].includes(root.dataset.workspaceLogin)
      && (qrAbort || qrObjectUrl)
      && changes.some(c => c.attributeName === 'data-workspace-login')) {
      loggedIn = true;
    }
    if (root.dataset.workspaceLogin === 'logged_out' && changes.some(c => c.attributeName === 'data-workspace-login')) {
      loggedIn = false;
    }
    syncWorkspaceUI();
  });
  observer.observe(root, { attributes: true, attributeFilter: ['data-workspace-active', 'data-workspace-ticket', 'data-workspace-login'] });
  const screenImg = page.querySelector('[data-interaction-image]');
  const kbInput = page.querySelector('[data-interaction-keyboard]');
  if (screenImg && kbInput) {
    screenImg.addEventListener('pointerup', () => {
      if (!kbInput.disabled) kbInput.focus({ preventScroll: true });
    });
  }

  document.addEventListener('visibilitychange', () => {
    if (document.visibilityState === 'hidden') stopQrLoop();
    else if (isActive() && mode === 'qr') scheduleQr(500);
  });
  window.addEventListener('pagehide', () => {
    stopped = true;
    syncWorkspaceUI();
  });
  window.addEventListener('pageshow', (event) => {
    if (!event.persisted) return;
    stopped = false;
    syncWorkspaceUI();
  });

  const runtime = document.getElementById('login-desktop-runtime-state');
  if (runtime) {
    const syncPill = () => {
      const leasePill = page.querySelector('[data-lease-pill]');
      if (leasePill) { leasePill.textContent = runtime.textContent; leasePill.className = runtime.className; }
    };
    new MutationObserver(syncPill).observe(runtime, { childList: true, characterData: true, subtree: true, attributes: true, attributeFilter: ['class'] });
  }

  setMode('qr');
  syncWorkspaceUI();
})();
