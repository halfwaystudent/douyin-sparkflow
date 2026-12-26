(() => {
  const root = document.getElementById("login-desktop-controls");
  const status = document.querySelector("[data-manual-status]");
  const back = document.querySelector("[data-manual-back]");
  const ticket = root.dataset.workspaceTicket;
  const destination = new URL(root.dataset.returnPath, location.origin);
  if (Number(root.dataset.consolePort)) destination.port = root.dataset.consolePort;
  let stopped = false, generation = 0, pending = false, hiddenTimer;
  const form = () => {
    const body = new FormData();
    body.set("ticket", ticket);
    body.set("csrf_token", root.dataset.csrfToken);
    return body;
  };
  const stop = () => {
    stopped = true;
    generation += 1;
    clearTimeout(hiddenTimer);
    root.dataset.workspaceActive = "0";
  };
  const inspecting = location.hash === "#inspect";
  const leave = (review) => {
    stop();
    if (review) destination.hash = "review";
    location.replace(destination.href);
  };
  const lost = () => {
    stop();
    status.textContent = "工作区已释放。请返回控制台重新申请。";
  };
  back.addEventListener("click", () => leave(inspecting));
  root.addEventListener("login-interaction-lease-lost", lost);
  const post = async (path) => {
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 9000);
    try {
      const response = await fetch(path, { method: "POST", body: form(), cache: "no-store", signal: controller.signal });
      if ([401, 403, 423].includes(response.status)) { lost(); return null; }
      if (!response.ok) throw new Error();
      return await response.json();
    } finally { clearTimeout(timeout); }
  };
  const check = async () => {
    if (stopped || pending || document.hidden) return;
    if (inspecting) {
      status.textContent = "请核对账号，完成后点「返回控制台」手动保存。";
      return;
    }
    pending = true;
    const version = generation;
    try {
      const state = await post("/login-desktop/interaction/status");
      if (version !== generation || stopped || document.hidden) return;
      if (state?.ok && (state.logged_in === true || state.review_ready === true)) { leave(true); return; }
      status.textContent = "登录成功后自动返回，请在控制台核对并保存。";
    } catch {
      if (!stopped) status.textContent = "暂时无法检查登录状态，正在重试。也可手动返回。";
    } finally { pending = false; }
  };
  document.addEventListener("visibilitychange", () => {
    generation += 1;
    clearTimeout(hiddenTimer);
    if (stopped) return;
    if (document.hidden) {
      hiddenTimer = setTimeout(() => {
        if (!stopped && document.hidden) {
          navigator.sendBeacon("/login-desktop/release", form());
          lost();
        }
      }, 120000);
    } else check();
  });
  // Returning to the console must leave the lease intact for manual save.
  window.addEventListener("pagehide", stop);
  window.addEventListener("pageshow", (event) => { if (event.persisted) location.reload(); });
  setInterval(() => {
    if (!stopped) post("/login-desktop/heartbeat").catch(() => {});
  }, 30000);
  setInterval(check, 4000);
  check();
})();
