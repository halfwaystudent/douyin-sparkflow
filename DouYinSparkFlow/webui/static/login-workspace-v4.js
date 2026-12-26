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
  let qrLoading = false;
  let stopped = false;

  const isActive = () => root.dataset.workspaceActive === '1' && Boolean(root.dataset.workspaceTicket);
  const ticket = () => root.dataset.workspaceTicket || '';

  const updateHint = () => {
    const hint = page.querySelector('[data-v4-hint]');
    if (!hint) return;
    hint.textContent = !isActive() ? '先启动登录浏览器，即可扫码或手动操作'
      : mode === 'qr' ? '打开抖音 App「扫一扫」；二维码过期可刷新'
      : '直接点击画面输入框打字，也可拖动完成滑块验证';
  };

  const syncWorkspaceUI = () => {
    const active = isActive();
    page.classList.toggle('workspace-active', active);
    page.querySelectorAll('[data-when-active]').forEach((el) => { el.hidden = !active; });
    page.querySelectorAll('[data-when-inactive]').forEach((el) => { el.hidden = active; });
    const portLabel = page.querySelector('[data-port-label]');
    if (portLabel) {
      const manualPort = Number(root.dataset.manualPort || 0);
      portLabel.textContent = manualPort ? `HTTPS :${manualPort}` : '与控制台同端口';
    }
    if (!active) stopQrLoop();
    else if (mode === 'qr' && !qrLoading && !qrObjectUrl) scheduleQr(200);
    if (refreshBtn) refreshBtn.disabled = !active;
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
    clearTimeout(qrTimer);
    qrTimer = setTimeout(loadQr, delay);
  }
  function stopQrLoop() {
    clearTimeout(qrTimer);
    qrTimer = null;
    if (qrAbort) { qrAbort.abort(); qrAbort = null; }
  }
  async function loadQr() {
    qrTimer = null;
    if (stopped || qrLoading || !isActive() || mode !== 'qr' || document.visibilityState !== 'visible') return;
    qrLoading = true;
    const controller = new AbortController();
    qrAbort = controller;
    let retryDelay = 3500;
    try {
      const res = await fetch('/login-desktop/qr', {
        credentials: 'same-origin',
        cache: 'no-store',
        headers: { 'X-SparkFlow-Workspace': ticket() },
        signal: controller.signal,
      });
      const ctype = res.headers.get('content-type') || '';
      if (ctype.includes('image/png') && res.ok) {
        const blob = await res.blob();
        if (controller.signal.aborted || !isActive()) return;
        const nextUrl = URL.createObjectURL(blob);
        if (qrObjectUrl) URL.revokeObjectURL(qrObjectUrl);
        qrObjectUrl = nextUrl;
        if (qrImg) { qrImg.src = nextUrl; qrImg.hidden = false; }
        if (qrStatus) qrStatus.hidden = true;
        retryDelay = 15000;
      } else {
        const data = await res.json().catch(() => ({}));
        if (qrStatus) {
          qrStatus.hidden = false;
          qrStatus.textContent = data.message || (data.state === 'starting' ? '二维码正在生成，请稍候…' : data.retryable ? '登录页正在准备二维码…' : '二维码暂不可用，可切换完整画面操作');
        }
        if (data.retry_after) retryDelay = Math.max(2, Math.min(15, Number(data.retry_after))) * 1000;
        if (res.status === 423) { stopQrLoop(); return; }
      }
    } catch (err) {
      if (err.name === 'AbortError') { qrLoading = false; return; }
      if (qrStatus) { qrStatus.hidden = false; qrStatus.textContent = '二维码读取超时，正在自动重试…'; }
      retryDelay = 5000;
    } finally {
      qrLoading = false;
      if (qrAbort === controller) qrAbort = null;
    }
    if (!stopped && isActive() && mode === 'qr') scheduleQr(retryDelay);
  }

  refreshBtn?.addEventListener('click', async () => {
    if (!isActive()) return;
    if (mode === 'screen') {
      page.querySelector('[data-interaction-refresh]')?.click();
      return;
    }
    refreshBtn.disabled = true;
    const original = refreshLabel ? refreshLabel.textContent : '';
    if (refreshLabel) refreshLabel.textContent = '正在刷新…';
    try {
      stopQrLoop();
      const form = new FormData();
      form.set('csrf_token', csrf);
      form.set('ticket', ticket());
      await fetch('/login-desktop/qr/refresh', { method: 'POST', body: form, credentials: 'same-origin', cache: 'no-store' });
      if (qrStatus) { qrStatus.hidden = false; qrStatus.textContent = '正在获取新二维码…'; }
      scheduleQr(500);
    } catch {
      if (qrStatus) { qrStatus.hidden = false; qrStatus.textContent = '刷新请求未完成，请再试一次或切换完整画面操作。'; }
      scheduleQr(3000);
    } finally {
      refreshBtn.disabled = false;
      if (refreshLabel) refreshLabel.textContent = original || '刷新二维码';
    }
  });

  page.querySelectorAll('[data-inline-start]').forEach((btn) => {
    btn.addEventListener('click', async () => {
      if (btn.disabled) return;
      btn.disabled = true;
      const label = btn.querySelector('span') || btn;
      const old = label.textContent;
      label.textContent = '正在启动登录环境…';
      const form = new FormData();
      form.set('csrf_token', csrf);
      if (btn.dataset.reloginUniqueId) form.set('relogin_unique_id', btn.dataset.reloginUniqueId);
      if (btn.dataset.reloginAccountRef) form.set('relogin_account_ref', btn.dataset.reloginAccountRef);
      if (btn.dataset.loginGeneration) form.set('login_generation', btn.dataset.loginGeneration);
      try {
        await fetch('/login-desktop/open', { method: 'POST', body: form, credentials: 'same-origin', cache: 'no-store' });
        document.dispatchEvent(new Event('visibilitychange'));
        setTimeout(() => document.dispatchEvent(new Event('visibilitychange')), 1200);
        setTimeout(syncWorkspaceUI, 1600);
      } catch {
        label.textContent = '启动失败，点击重试';
      } finally {
        setTimeout(() => { btn.disabled = false; label.textContent = old; }, 2500);
      }
    });
  });

  openPortBtn?.addEventListener('click', () => {
    const trigger = document.querySelector('[data-browser-open], .login-desktop-open');
    if (trigger) trigger.click();
  });

  page.querySelector('[data-v4-release]')?.addEventListener('click', () => {
    const close = page.querySelector('.login-desktop-close');
    if (close) close.click();
  });

  const observer = new MutationObserver(() => syncWorkspaceUI());
  observer.observe(root, { attributes: true, attributeFilter: ['data-workspace-active', 'data-workspace-ticket'] });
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
    stopQrLoop();
    if (qrObjectUrl) URL.revokeObjectURL(qrObjectUrl);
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
