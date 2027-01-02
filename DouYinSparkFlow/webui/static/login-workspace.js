(() => {
  const root = document.getElementById("login-desktop-controls");
  if (!root) return;
  const section = document.getElementById("interactive-login-section");
  const browserOpen = document.querySelector("[data-browser-open], .login-desktop-open");
  const entry = document.querySelector("[data-login-entry]");
  const manualPort = Number(root.dataset.manualPort);
  let manualRequested = false, handingOff = false, checkingPort = false, acquiringWorkspace = false;
  let reviewing = location.hash === "#review";
  const startRequested = location.hash === "#start";
  const clearFragment = () => history.replaceState(null, "", location.pathname + location.search);
  if (startRequested) clearFragment();
  const enterManual = async () => {
    if (!manualRequested || checkingPort || handingOff || !canUseWorkspace() || !workspace.active || !workspace.ticket) return;
    if (!location.origin || location.origin === "null") return;
    const heldTicket = workspace.ticket;
    const destination = new URL("/manual-login", location.origin);
    if (reviewing) destination.hash = "inspect";
    if (manualPort && location.protocol === "https:") {
      destination.port = String(manualPort);
      const controller = new AbortController();
      const deadline = setTimeout(() => controller.abort(), 3000);
      checkingPort = true;
      try {
        await fetch(new URL("/manual-ready", destination), {
          method: "HEAD", mode: "no-cors", credentials: "omit", cache: "no-store", signal: controller.signal,
        });
      } catch { destination.port = location.port; }
      finally { clearTimeout(deadline); checkingPort = false; }
    }
    if (!manualRequested || !canUseWorkspace() || heldTicket !== workspace.ticket || !workspace.active) return;
    handingOff = true;
    location.replace(destination.href);
  };

  const csrfToken = root.dataset.csrfToken || "";
  const runtimeState = document.getElementById("login-desktop-runtime-state");
  const statusText = document.getElementById("login-desktop-status-text");
  let timer = null;
  let heartbeatTimer = null;
  let pageActive = true, lifecycleVersion = 0, resumeChecking = false;
  let statusController = null, statusAgain = false, statusFailures = 0;
  let lastHeartbeatAt = 0, browserLoginLabel = "", desktopState = {};
  let identifyingTicket = "";
  const transientRequests = new Set();
  const canUseWorkspace = () => pageActive && !resumeChecking && !bindingBusy && !bindingNeedsReview && document.visibilityState === "visible";
  const publishWorkspace = () => {
    renderPendingLogin();
    root.dataset.workspaceTicket = workspace.ticket || "";
    root.dataset.workspaceLogin = desktopState.logged_in === true ? "logged_in"
      : desktopState.verification_required ? "verification"
      : reviewing ? "review" : desktopState.login_state === "logged_out" ? "logged_out" : "unknown";
    root.dataset.workspaceActive = workspace.state === "active" && workspace.active && canUseWorkspace() ? "1" : "0";
  };
  // Until this time, status checks leave the
  // status text alone, so "saving..." or a save error stays readable.
  let statusHeldUntil = 0;
  const statusHeld = () => Date.now() < statusHeldUntil;
  let workspace = { state: "closed", active: false, position: 0, ticket: "" };
  let workspaceVersion = 0;
  let bindingBusy = false;
  let bindingNeedsReview = false;
  const requestedRelogin = document.querySelector(".login-desktop-open[data-relogin-unique-id]")?.dataset.reloginUniqueId || "";
  const requestedRef = document.querySelector(".login-desktop-open[data-relogin-account-ref]")?.dataset.reloginAccountRef || "";
  const requestedGeneration = document.querySelector(".login-desktop-open[data-login-generation]")?.dataset.loginGeneration || "";
  const workspaceRequest = () => requestedRef ? { mode: "relogin", relogin_unique_id: requestedRelogin, relogin_account_ref: requestedRef, login_generation: requestedGeneration } : { mode: "add" };
  const bindingResult = document.querySelector("[data-binding-result]");
  // Returning from the manual browser preserves the lease, but creates no account.
  const saveButton = document.querySelector(".login-desktop-save");
  const pendingNotice = document.createElement("section");
  pendingNotice.className = "callout";
  pendingNotice.dataset.pendingLogin = "";
  pendingNotice.hidden = true;
  pendingNotice.setAttribute("role", "status");
  const pendingText = document.createElement("div");
  const pendingTitle = document.createElement("strong");
  pendingTitle.textContent = "尚未保存";
  const pendingDetail = document.createElement("p");
  pendingText.append(pendingTitle, pendingDetail);
  const openSlot = document.createComment("manual-open");
  browserOpen?.before(openSlot);
  const saveSlot = document.createComment("login-save");
  if (saveButton) {
    saveButton.before(saveSlot);
    pendingNotice.append(pendingText);
    (bindingResult || section || root).before(pendingNotice);
  }
  const pendingLogin = () => pageActive && workspace.active && workspace.state === "active" &&
    workspace.ticket && (reviewing || desktopState.logged_in === true) && !bindingBusy && !bindingNeedsReview && !handingOff;
  const renderPendingLogin = () => {
    if (!saveButton) return;
    const show = pendingLogin() && !manualRequested;
    saveButton.hidden = !show;
    if (entry) entry.hidden = Boolean(show || bindingBusy || bindingNeedsReview);
    if (show && saveButton.parentElement !== pendingNotice) {
      saveButton.classList.replace("button-soft", "button-primary");
      pendingNotice.append(saveButton);
      if (browserOpen) {
        browserOpen.classList.replace("button-primary", "button-quiet");
        pendingNotice.append(browserOpen);
      }
    } else if (!show && saveButton.parentElement === pendingNotice) {
      saveButton.classList.replace("button-primary", "button-soft");
      saveSlot.after(saveButton);
      if (browserOpen) {
        browserOpen.classList.replace("button-quiet", "button-primary");
        openSlot.after(browserOpen);
      }
    }
    pendingNotice.hidden = !show;
    if (!show) return;
    const action = saveButton.dataset.reloginAccountRef ? "保存登录态" : "保存新账号";
    const afterSave = root.dataset.setupInProgress === "1" ? "保存后可继续设置。" : "保存成功后会自动进入账号列表。";
    const detail = `请核对账号并点「${action}」。${afterSave}`;
    if (pendingDetail.textContent !== detail) pendingDetail.textContent = detail;
  };
  document.addEventListener("click", (event) => {
    if (event.defaultPrevented || event.button !== 0 || event.ctrlKey || event.metaKey || event.shiftKey ||
        event.altKey || !pendingLogin()) return;
    const link = event.target.closest?.("a[href]");
    if (!link || link.hasAttribute("download") || (link.target && link.target !== "_self")) return;
    if (!location.origin || location.origin === "null") return;
    const url = new URL(link.href, location.href);
    if (url.origin !== location.origin || !["/accounts", "/accounts/"].includes(url.pathname)) return;
    if (!window.confirm("本次登录尚未保存。现在去账号列表会关闭登录窗口，需要重新登录。确定放弃并离开吗？")) {
      event.preventDefault();
      saveButton?.focus();
    }
  });
  let bindingResultVersion = 0;
  let saveOperation = null, saveReadVersion = 0;
  const saveCheckButton = bindingResult?.querySelector("[data-recheck-login-save]");
  const saveCheckStatus = bindingResult?.querySelector("[data-save-check-status]");
  const setBindingBusy = (busy, { uncertain = false } = {}) => {
    bindingBusy = busy;
    bindingNeedsReview = bindingNeedsReview || uncertain;
    publishWorkspace();
    if (!busy && !bindingNeedsReview) scheduleHiddenRelease();
    document.querySelectorAll(".login-desktop-open, .login-desktop-save, [data-inline-start], [data-browser-open], .login-desktop-close, .login-desktop-reset").forEach((button) => {
      button.disabled = bindingBusy || bindingNeedsReview;
    });
  };
  const showBindingResult = (account, message, { pending = false, uncertain = false, failed = false } = {}) => {
    if (!bindingResult) return;
    bindingResult.hidden = false;
    bindingResult.querySelector("[data-binding-result-title]").textContent = uncertain ? "保存结果待核对" : failed ? "账号已保存，核验未通过" : pending ? "账号已保存，登录待确认" : "账号已保存";
    bindingResult.querySelector("[data-binding-result-message]").textContent = message;
    const next = bindingResult.querySelector("[data-binding-next]");
    next.hidden = false;
    if (saveCheckButton) { saveCheckButton.hidden = !(uncertain && saveOperation); saveCheckButton.disabled = false; }
    if (saveCheckStatus) saveCheckStatus.hidden = true;
    const preferences = bindingResult.querySelector("[data-binding-preferences]");
    const ref = account?.account_ref || "";
    const id = account?.unique_id || "";
    const continueSetup = !uncertain && ref && root.dataset.setupInProgress === "1";
    if (preferences) {
      preferences.hidden = uncertain || failed || !ref;
      if (!preferences.hidden) preferences.href = `/preferences/streak?account_ref=${encodeURIComponent(ref)}`;
      else preferences.removeAttribute("href");
    }
    next.href = continueSetup
      ? `/setup?account_ref=${encodeURIComponent(ref)}`
      : (ref || id) ? `/accounts?_anchor=account-${encodeURIComponent(ref || id)}` : "/accounts";
    next.textContent = uncertain ? "查看账号列表" : continueSetup ? "继续设置" : "选择好友和群";
    bindingResult.scrollIntoView({ block: "nearest", behavior: "smooth" });
  };
  const followBindingVerification = async (account) => {
    const version = ++bindingResultVersion;
    if (!account?.account_ref) return;
    for (let attempt = 0; attempt < 740; attempt += 1) {
      await new Promise((resolve) => window.setTimeout(resolve, attempt < 20 ? 5000 : 15000));
      if (version !== bindingResultVersion) return;
      if (document.visibilityState !== "visible") continue;
      const controller = new AbortController();
      const deadline = window.setTimeout(() => controller.abort(), 10000);
      try {
        const response = await fetch(`/accounts/binding-status?account_ref=${encodeURIComponent(account.account_ref)}`, {
          credentials: "same-origin", cache: "no-store", signal: controller.signal,
        });
        if (!response.ok) return;
        const data = await response.json();
        if (version !== bindingResultVersion) return;
        const current = (data.accounts || []).find((row) => row.account_ref === account.account_ref);
        if (!current) {
          showBindingResult(null, "账号已移除或权限已变化，请重新打开账号页核对。", { uncertain: true });
          return;
        }
        if (account.login_generation && account.login_generation !== current.login_generation) {
          showBindingResult(current, "这个账号的登录已在另一操作中更新，请到账号页查看最新核验结果。", { pending: true });
          return;
        }
        const state = current.verification?.state || "verified";
        if (state === "verifying") continue;
        const reason = current.session?.hint || "";
        const message = state === "verified" && current.identity_state === "verified"
          ? `账号 ${current.username} 的登录验证已通过，可以继续选择目标。`
          : state === "login_required" || state === "identity_conflict" || current.identity_state === "conflict"
            ? `账号需要重新登录。${reason}`
            : `登录已保存。${reason || "请到账号页查看验证结果。"}`;
        showBindingResult(current, message, { pending: state !== "verified" || current.identity_state !== "verified", failed: state === "login_required" || state === "identity_conflict" || current.identity_state === "conflict" });
        return;
      } catch { /* Keep the saved result and its account link visible. */ }
      finally { window.clearTimeout(deadline); }
    }
  };
  const setStatus = (text, tone = "") => {
    if (!pageActive) return;
    if (statusText) statusText.textContent = text;
    if (runtimeState) {
      runtimeState.className = `pill${tone ? ` ${tone}` : ""}`;
      // The label follows the workspace state; the tone only colours it. A
      // held workspace near its lease renewal is warning-toned but still in use.
      const state = workspace ? workspace.state : "";
      runtimeState.textContent =
        tone === "danger"
          ? "异常"
          : state === "active"
            ? "使用中"
            : state === "queued"
              ? "排队中"
              : state === "resetting"
                ? "清理中"
                : "空闲";
    }
  };

  const postForm = async (url, payload = {}) => {
    const formData = new FormData();
    formData.set("csrf_token", csrfToken);
    Object.entries(payload).forEach(([key, value]) => formData.set(key, String(value ?? "")));
    const controller = new AbortController();
    const version = lifecycleVersion;
    const binding = url === "/login-desktop/save";
    if (!binding) transientRequests.add(controller);
    const timeout = url === "/login-desktop/save" ? (payload.async_save ? 12000 : 120000) : url.endsWith("/open") ? 100000 : 20000;
    const deadline = window.setTimeout(() => controller.abort(), timeout);
    let response, data;
    try {
      response = await fetch(url, { method: "POST", body: formData, credentials: "same-origin", cache: "no-store", signal: controller.signal });
      data = await response.json().catch((error) => {
        if (error.name === "AbortError") throw error;
        if (binding) throw error;
        return {};
      });
    } catch (error) {
      if (binding) {
        const uncertain = new Error("请求没有返回完整结果，服务器可能仍在保存。请先核对账号，不要重复提交。");
        uncertain.bindingUncertain = true;
        throw uncertain;
      }
      throw error;
    } finally { window.clearTimeout(deadline); transientRequests.delete(controller); }
    if (!binding && (!pageActive || version !== lifecycleVersion)) throw new DOMException("页面已离开", "AbortError");
    if (!response.ok || data.ok === false) {
      const error = new Error(data.error || `请求失败：${response.status}`);
      // Keep the server's grading (category / categoryLabel / retryable) so
      // callers can render an actionable message instead of a bare string.
      error.payload = data;
      if (binding && response.status >= 500 && data.binding_pending !== false) {
        error.bindingUncertain = true;
        error.message = "服务器没有返回确定的保存结果，请先到账号页核对，暂时不要重复提交。";
      }
      // 423 is the lease gate: this session no longer holds the login
      // workspace, which callers must recover from instead of reporting the
      // login-desktop service as broken.
      error.payload.leaseLost = response.status === 423;
      throw error;
    }
    return data;
  };

  // A legacy account record has no bound platform UID and its old login could
  // not be checked: the server asks the operator once (issue #41). The token is
  // opaque, single-use and expires; it carries no cookie or session material.
  const confirmIdentityMigration = (info) => {
    const minutes = Math.max(1, Math.round(Number(info.expires_in || 600) / 60));
    return window.confirm(
      "这条旧账号记录无法自动核实身份（旧登录已失效）。\n\n" +
        `账号：${info.username || "未命名"}\n` +
        `历史 ID：${info.history_id || "无"}（${info.history_id_type || "类型未知"}）\n` +
        `本次登录的平台 UID：${info.platform_uid || ""}\n` +
        (info.display_id ? `本次页面显示的 ID：${info.display_id}\n` : "") +
        "\n点“确定”＝确认本次登录的就是这个原账号：绑定平台 UID，保留它的目标、发送记录和归属" +
        `（${minutes} 分钟内有效，只能使用一次）；\n` +
        "点“取消”＝不做任何改动。",
    );
  };
  const identityFailureText = (error) => {
    const payload = (error && error.payload) || {};
    const label = payload.identityLabel || payload.categoryLabel;
    const hint = payload.hint ? ` ${payload.hint}` : "";
    const retry = payload.retryable ? " 可稍后重试。" : "";
    return `${label ? `【${label}】` : ""}${error.message}${hint}${retry}`;
  };

  const setRecoverVisible = (visible) => {
    const button = root.querySelector("[data-recover-login-workspace]");
    if (button) button.hidden = !visible;
  };
  const endReview = () => {
    reviewing = false;
    if (location.hash === "#review") clearFragment();
    browserLoginLabel = "";
    desktopState = {};
  };
  const renderWorkspace = (next, desktop = null) => {
    // A release also clears the cached page before a back/forward restore.
    if (!pageActive && next) return;
    const previous = workspace;
    workspace = next || { state: "closed", active: false, ticket: "" };
    if (previous.ticket !== workspace.ticket || previous.state !== workspace.state) workspaceVersion += 1;
    const active = workspace.state === "active" && workspace.active && workspace.ticket;
    const queued = workspace.state === "queued";
    if (!active || identifyingTicket !== workspace.ticket) identifyingTicket = "";
    if (!active || (previous.ticket && previous.ticket !== workspace.ticket)) endReview();
    if (active && desktop && Object.prototype.hasOwnProperty.call(desktop, "logged_in")) {
      desktopState = desktop;
      if (desktop.logged_in === true || (desktop.review_ready === true && desktop.login_state === "unknown")) {
        identifyingTicket = "";
        reviewing = true;
        browserLoginLabel = desktop.username || desktop.unique_id || "";
      } else if (desktop.login_state === "logged_out" || desktop.verification_required) {
        identifyingTicket = desktop.verification_required ? workspace.ticket : "";
        endReview();
        desktopState = desktop;
      }
      else browserLoginLabel = "";
    }
    if (browserOpen) browserOpen.disabled = Boolean(bindingBusy || bindingNeedsReview || acquiringWorkspace || queued || handingOff);
    if (inlineStart) inlineStart.disabled = Boolean(bindingBusy || bindingNeedsReview || acquiringWorkspace || queued || handingOff);
    const close = root.querySelector(".login-desktop-close");
    if (close) close.hidden = !active && !queued;
    const reset = root.querySelector(".login-desktop-reset");
    if (reset) reset.hidden = !active && !queued && workspace.state !== "resetting";
    publishWorkspace();
    if (active && manualRequested) {
      setStatus("正在打开全屏手动登录…");
      enterManual();
      return;
    }
    if (statusHeld() || acquiringWorkspace || bindingNeedsReview) return;
    if (queued) {
      setStatus(`正在排队，前面还有 ${Math.max(0, Number(workspace.position || 1) - 1)} 人。轮到你时将自动打开全屏页。`, "warning");
    } else if (active && browserLoginLabel) {
      setStatus(`当前账号为 ${browserLoginLabel}，请核对后手动保存。`, "success");
    } else if (active && reviewing) {
      setStatus("尚未读取到账号信息。可点「打开全屏手动窗口」核对账号，确认无误后返回这里手动保存。", "warning");
    } else if (active && desktopState.verification_required) {
      setStatus("请切换到「完整画面」处理验证或弹窗。", "warning");
    } else if (active && identifyingTicket) {
      setStatus("正在识别账号，请稍候。");
    } else if (active) {
      setStatus("登录浏览器已启动，请扫码或切换到「完整画面」继续。", "success");
    } else if (workspace.state === "resetting") {
      setStatus("正在清理上一次登录，请稍候。", "warning");
    } else {
      setStatus("当前未分配工作区，请启动登录浏览器。");
    }
  };
  const recoverLease = () => {
    manualRequested = false;
    renderWorkspace(null);
    setRecoverVisible(true);
    setStatus("工作区已释放。请重新打开全屏手动登录。", "warning");
  };
  const scheduleStatus = (delay) => {
    window.clearTimeout(timer);
    timer = pageActive && document.visibilityState === "visible" ? window.setTimeout(pollStatus, delay) : null;
  };
  let statusPolling = false;
  const pollStatus = async () => {
    if (!pageActive || document.visibilityState !== "visible" || bindingBusy || bindingNeedsReview) { scheduleStatus(5000); return; }
    if (statusPolling) { statusAgain = statusAgain || resumeChecking; return; }
    window.clearTimeout(timer);
    statusPolling = true;
    const controller = new AbortController();
    statusController = controller;
    const version = lifecycleVersion;
    const ownershipOnly = resumeChecking;
    const deadline = window.setTimeout(() => controller.abort(), 10000);
    const heldTicket = workspace.ticket;
    try {
      const statusUrl = workspace.state === "active" && !ownershipOnly ? "/login-desktop/status" : "/login-desktop/workspace-status";
      const response = await fetch(statusUrl, { credentials: "same-origin", cache: "no-store", signal: controller.signal });
      if (heldTicket !== workspace.ticket || version !== lifecycleVersion || !pageActive || document.visibilityState !== "visible") return;
      if (response.status === 423) {
        recoverLease();
        return;
      }
      if (response.status === 401) {
        renderWorkspace({ state: "closed", active: false, position: 0, ticket: "" });
        setRecoverVisible(false);
        setStatus("登录状态已失效，请重新登录控制台。", "danger");
        return;
      }
      const data = await response.json();
      if (heldTicket !== workspace.ticket || version !== lifecycleVersion || !pageActive || document.visibilityState !== "visible") return;
      if (!response.ok || data.ok === false) {
        setStatus(data.error || "登录工作区暂时不可用，请稍后重试。", "danger");
        return;
      }
      if (data.workspace && data.workspace.state === "active" && data.workspace.active) {
        setRecoverVisible(false);
      }
      statusFailures = 0;
      resumeChecking = false;
      if (acquiringWorkspace || bindingBusy || bindingNeedsReview) return;
      if (!heldTicket && data.workspace?.active) statusAgain = true;
      if (data.workspace?.state === "queued") manualRequested = true;
      if (data.workspace?.state === "closed") manualRequested = false;
      renderWorkspace(data.workspace, data.desktop || data);
    } catch (error) {
      if (version === lifecycleVersion && pageActive && document.visibilityState === "visible") {
        statusFailures += 1;
        setStatus(error.name === "AbortError" ? "状态检查响应较慢，将自动重试。" : `状态检查失败：${error.message}`, "warning");
        if (resumeChecking) setRecoverVisible(true);
      }
    } finally {
      window.clearTimeout(deadline);
      if (statusController === controller) statusController = null;
      statusPolling = false;
      const delay = statusAgain || (ownershipOnly && !resumeChecking) ? 100
        : statusFailures ? Math.min(60000, 5000 * 2 ** Math.min(statusFailures - 1, 4))
        : workspace.state === "queued" || workspace.state === "resetting" ? 4000
        : workspace.state === "active" ? (identifyingTicket || (reviewing && !browserLoginLabel) ? 4000 : 20000) : 30000;
      statusAgain = false;
      scheduleStatus(delay);
    }
  };

  let heartbeatPending = false;
  const heartbeat = async () => {
    if (!pageActive || resumeChecking || heartbeatPending || workspace.state !== "active" || !workspace.active || !workspace.ticket) return;
    if (Date.now() - lastHeartbeatAt < 25000) return;
    const heldTicket = workspace.ticket;
    const version = workspaceVersion;
    heartbeatPending = true;
    lastHeartbeatAt = Date.now();
    try {
      const data = await postForm("/login-desktop/heartbeat", { ticket: heldTicket });
      if (heldTicket !== workspace.ticket || version !== workspaceVersion) return;
      renderWorkspace(data.workspace);
    } catch (error) {
      if (heldTicket !== workspace.ticket || version !== workspaceVersion) return;
      if (error.payload && error.payload.leaseLost) {
        recoverLease();
        return;
      }
      setStatus("工作区续期暂未收到回应，正在核对状态；请先保留当前页面。", "warning");
      pollStatus();
    } finally { heartbeatPending = false; }
  };

  const inlineStart = root.querySelector("[data-inline-start]");
  const openWorkspace = async (manual) => {
    if (!canUseWorkspace() || handingOff || acquiringWorkspace || checkingPort) return;
    manualRequested = manual;
    if (workspace.active && workspace.ticket) {
      if (manual) await enterManual();
      return;
    }
    if (workspace.state === "queued") return;
    acquiringWorkspace = true;
    if (browserOpen) browserOpen.disabled = true;
    if (inlineStart) inlineStart.disabled = true;
    bindingResultVersion += 1;
    if (bindingResult) bindingResult.hidden = true;
    statusHeldUntil = 0;
    setStatus(manual ? "正在启动全屏登录窗口，请稍候…" : "正在启动登录浏览器，请稍候…");
    try {
      const data = await postForm("/login-desktop/open", workspaceRequest());
      acquiringWorkspace = false;
      if (!data.workspace?.active && data.workspace?.state !== "queued") manualRequested = false;
      renderWorkspace(data.workspace, data.desktop);
      scheduleStatus(!manual && data.workspace?.active ? 100 : 4000);
    } catch (error) {
      manualRequested = false;
      if (pageActive && error.name !== "AbortError") setStatus(`启动登录浏览器失败：${error.message}`, "danger");
    } finally {
      acquiringWorkspace = false;
      if (browserOpen) browserOpen.disabled = handingOff || workspace.state === "queued" || bindingBusy || bindingNeedsReview;
      if (inlineStart) inlineStart.disabled = workspace.state === "queued" || bindingBusy || bindingNeedsReview;
    }
  };
  const openManual = () => openWorkspace(true);
  browserOpen?.addEventListener("click", openManual);
  inlineStart?.addEventListener("click", () => openWorkspace(false));
  root.querySelector("[data-recover-login-workspace]")?.addEventListener("click", () => {
    setRecoverVisible(false);
    checkOwnership();
  });

  // Saving exports the login, verifies it in a second browser and releases the
  // workspace: tens of seconds on this host. Without feedback the operator
  // clicked again, and the second save raced the first one's release.
  let savingTimer = null;
  const setSaving = (saving, { keepDisabled = false } = {}) => {
    window.clearInterval(savingTimer);
    savingTimer = null;
    setBindingBusy(saving);
    document.querySelectorAll(".login-desktop-save").forEach((item) => {
      item.disabled = saving || keepDisabled;
    });
    // Whatever is shown next (result or error) stays readable for a while.
    statusHeldUntil = saving ? Infinity : Date.now() + 8000;
    if (!saving) return;
    const startedAt = Date.now();
    const render = () => {
      const seconds = Math.round((Date.now() - startedAt) / 1000);
      setStatus(`正在核对保存结果…已等待 ${seconds} 秒，请不要重复保存。`, "warning");
    };
    render();
    savingTimer = window.setInterval(render, 1000);
  };
  const saveUncertain = (message) => {
    const error = new Error(message);
    error.bindingUncertain = true;
    return error;
  };
  const saveError = (payload, status) => {
    const error = new Error(payload.error || `保存未完成（HTTP ${status}）`);
    error.payload = { ...payload, leaseLost: Number(status) === 423 };
    return error;
  };
  const showSaveUncertain = (operation, message) => {
    if (operation !== saveOperation || !pageActive) return;
    setSaving(false, { keepDisabled: true });
    setBindingBusy(false, { uncertain: true });
    const text = message + " 账号列表里暂时没有记录，也不代表保存失败。可以点“重新检查保存结果”，只查询这次操作，不会重复保存。";
    setStatus(message, "warning");
    showBindingResult(null, text, { uncertain: true });
  };
  const showSaveProgress = (operation, detail) => {
    if (operation !== saveOperation || !pageActive || !bindingResult) return;
    bindingResult.hidden = false;
    bindingResult.querySelector("[data-binding-result-title]").textContent = "正在核对保存结果";
    bindingResult.querySelector("[data-binding-result-message]").textContent = "保存任务已发出，正在核对登录信息和账号身份。请保留本页，不必重复保存。";
    bindingResult.querySelector("[data-binding-next]").hidden = true;
    const preferences = bindingResult.querySelector("[data-binding-preferences]");
    if (preferences) preferences.hidden = true;
    if (saveCheckButton) { saveCheckButton.hidden = false; saveCheckButton.disabled = true; }
    if (saveCheckStatus) { saveCheckStatus.hidden = false; if (saveCheckStatus.textContent !== detail) saveCheckStatus.textContent = detail; }
  };
  const observeSave = async (operation) => {
    if (operation.checking) return operation.checking;
    const version = saveReadVersion;
    const until = Date.now() + 180000;
    const valid = () => operation === saveOperation && pageActive && version === saveReadVersion;
    const checkCurrent = () => {
      if (!valid()) {
        const error = new Error("页面已离开，返回后可以继续检查这次保存。");
        error.saveSuspended = true;
        throw error;
      }
      if (workspace.ticket && workspace.ticket !== operation.ticket) throw saveUncertain("工作区已切换，这次保存的结果需要单独核对。");
    };
    const check = async () => {
      let failures = 0;
      while (Date.now() < until) {
        checkCurrent();
        const controller = new AbortController();
        operation.controller = controller;
        const deadline = window.setTimeout(() => controller.abort(), Math.min(12000, until - Date.now()));
        try {
          const response = await fetch(`/login-desktop/save/status?operation_id=${encodeURIComponent(operation.id)}`, {
            credentials: "same-origin", cache: "no-store", signal: controller.signal,
          });
          const data = await response.json();
          checkCurrent();
          if (response.status === 401 || response.status === 403) throw saveUncertain("平台会话或权限已变化，请重新登录平台后核对保存结果。");
          if (response.status === 404) throw saveUncertain("暂未查到这次保存的任务记录，可能尚未接收或记录已过期。请稍后重新检查。");
          if (response.status === 409 && data.binding_pending) throw saveUncertain(data.error || "账号登录状态已更新，请核对最新结果。");
          if (!response.ok || data.ok === false) throw new Error(data.error || `检查响应 ${response.status}`);
          if (data.ticket && data.ticket !== operation.ticket) throw saveUncertain("这条保存记录属于之前的工作区，请在账号页单独核对。");
          if (data.operation_id && data.operation_id !== operation.id) throw saveUncertain("保存任务编号不一致，请重新检查这次保存。");
          if (data.state === "done" || data.state === "failed") {
            if (!data.result || typeof data.result !== "object" || Array.isArray(data.result)) throw saveUncertain("服务器没有返回完整的保存结果。");
            if (data.state === "failed" || data.result.ok === false) throw saveError(data.result, data.http_status || 400);
            return data.result;
          }
          if (data.state === "uncertain") throw saveUncertain(data.result?.error || data.message || "服务器暂时无法确认最终保存结果。");
          if (data.state !== "running") throw saveUncertain("保存任务返回了未知状态，请重新检查。");
          failures = 0;
          showSaveProgress(operation, data.message || "服务器仍在处理，请保留当前页面。");
        } catch (error) {
          if (!valid() || error.saveSuspended || error.bindingUncertain || error.payload) throw error;
          failures += 1;
          showSaveProgress(operation, error.name === "AbortError"
            ? "本次结果检查超时，正在继续核对；不会再次提交保存。"
            : "暂时没有收到检查回应，正在重试查询；不会再次提交保存。");
        } finally {
          window.clearTimeout(deadline);
          if (operation.controller === controller) operation.controller = null;
        }
        checkCurrent();
        await new Promise((resolve) => {
          operation.cancelWait = () => { window.clearTimeout(operation.waitTimer); resolve(); };
          operation.waitTimer = window.setTimeout(resolve, Math.min(until - Date.now(), failures ? Math.min(10000, 2500 * failures) : document.visibilityState === "visible" ? 2000 : 5000));
        });
        operation.cancelWait = null;
      }
      throw saveUncertain("已等待 3 分钟，尚未收到最终保存结果。后台可能仍在处理。");
    };
    operation.checking = check().finally(() => {
      operation.checking = null;
      if (operation === saveOperation && saveCheckButton) saveCheckButton.disabled = false;
    });
    return operation.checking;
  };
  const finishSavedLogin = (operation, data) => {
    if (operation !== saveOperation || !pageActive) return;
    if (!data.account || (!data.account.account_ref && !data.account.unique_id)) throw saveUncertain("保存响应缺少账号信息，请重新检查最终结果。");
    saveOperation = null;
    bindingNeedsReview = false;
    setSaving(false, { keepDisabled: true });
    endReview();
    renderWorkspace(data.workspace);
    if (data.verified === false) {
      // The cookies were stored, but the login state is not usable: show the
      // reason instead of a success toast.
      setStatus(
        `已保存登录态，但验证未通过：${data.verification_error || "登录态不可用"}`,
        "danger",
      );
      showBindingResult(data.account, data.verification_error || "账号已保存，但登录验证没有通过，请在账号页重新登录。", { pending: true, failed: true });
      return;
    }
    // A login save starts a friend refresh; when it could not start, say why
    // instead of leaving the operator waiting for a list that never updates.
    // The login state is re-checked after the save, in the background.
    const refreshNote =
      data.verification === "pending"
        ? "，浏览器空闲后会自动验证，验证通过后刷新好友，无需重复登录"
        : data.friend_refresh === "started"
        ? ""
        : data.friend_refresh === "busy"
          ? "（发送任务正在运行，好友列表稍后会自动刷新）"
          : data.friend_refresh === "running"
            ? "（好友列表正在刷新中）"
            : "（好友列表未自动刷新，可手动点刷新）";
    const identityNote = data.identityLabel ? `（${data.identityLabel}）` : "";
    setStatus(
      `已保存登录账号：${data.account?.username || ""}${identityNote}${refreshNote}`,
      data.verification === "pending" || data.friend_refresh === "started" ? "success" : "warning",
    );
    showBindingResult(data.account, `已保存账号 ${data.account?.username || ""}${refreshNote}。接下来选择好友或群，再设置自己的发送内容。`, { pending: data.verification === "pending" });
    if (data.verification === "pending") followBindingVerification(data.account);
    const next = bindingResult?.querySelector("[data-binding-next]");
    const version = bindingResultVersion;
    if (next && next.pathname === "/accounts" && data.account?.account_ref) {
      next.textContent = "查看账号";
      window.setTimeout(() => {
        if (version === bindingResultVersion && pageActive && !document.hidden && !workspace.ticket &&
            !bindingBusy && !bindingNeedsReview && !handingOff && next.pathname === "/accounts") location.replace(next.href);
      }, 1800);
    }
  };
  const settleSave = async (operation, read) => {
    const version = saveReadVersion;
    try {
      const data = await read();
      if (version !== saveReadVersion) { const error = new Error("页面已离开"); error.saveSuspended = true; throw error; }
      if (workspace.ticket && workspace.ticket !== operation.ticket) throw saveUncertain("工作区已切换，原保存结果仍需单独核对。");
      if (operation === saveOperation && pageActive) finishSavedLogin(operation, data);
    } catch (error) {
      if (operation !== saveOperation || !pageActive) return;
      if (error.saveSuspended || version !== saveReadVersion) { showSaveUncertain(operation, "页面已返回，可以继续检查上一次保存。"); return; }
      if (error.bindingUncertain) { showSaveUncertain(operation, error.message); return; }
      bindingNeedsReview = false;
      setSaving(false);
      const info = error.payload?.identity_confirmation;
      const candidates = error.payload?.duplicate_candidates || (error.payload?.duplicate_candidate ? [error.payload.duplicate_candidate] : []);
      if ((info || candidates.length) && operation.confirmations < 3) {
        let extra = null;
        if (info && confirmIdentityMigration(info)) extra = { confirm_identity: info.token };
        else if (!info && candidates.length === 1 && window.confirm(
          `已有一个同名账号（${candidates[0].username || "未命名"}）。\n\n点“确定”＝更新这个已有账号，保留目标和发送记录；\n点“取消”＝放弃保存，不做任何改动。`,
        )) extra = { merge_with: candidates[0].account_ref };
        if (extra) { startSave({ ...operation.payload, ...extra }, operation.confirmations + 1); return; }
        if (candidates.length > 1) error.message = "有多个同名账号，请先到账号页确认要更新哪一个，再重新保存。";
        else { error.cancelled = true; error.message = "已取消保存，没有改动任何账号。"; }
      }
      saveOperation = null;
      if (saveCheckButton) saveCheckButton.hidden = true;
      if (saveCheckStatus) saveCheckStatus.hidden = true;
      if (bindingResult) {
        bindingResult.hidden = false;
        bindingResult.querySelector("[data-binding-result-title]").textContent = error.cancelled ? "已取消保存" : "保存未完成";
        bindingResult.querySelector("[data-binding-result-message]").textContent = error.payload?.identityState ? identityFailureText(error) : error.message;
        const next = bindingResult.querySelector("[data-binding-next]");
        next.hidden = false; next.href = "/accounts"; next.textContent = "查看账号列表";
        const preferences = bindingResult.querySelector("[data-binding-preferences]");
        if (preferences) preferences.hidden = true;
      }
      statusHeldUntil = Date.now() + 10000;
      setStatus(error.cancelled ? error.message : `登录账号未保存：${error.message}`, error.cancelled ? "" : "warning");
      if (error.payload?.leaseLost) recoverLease();
      else pollStatus();
    }
  };
  const startSave = (payload, confirmations = 0) => {
    let id;
    try { id = Array.from(crypto.getRandomValues(new Uint8Array(16)), (value) => value.toString(16).padStart(2, "0")).join(""); }
    catch { setStatus("浏览器无法生成安全的保存编号，请使用 HTTPS 重新打开本页。", "warning"); return; }
    const operation = { id, ticket: payload.ticket, payload, confirmations, startedAt: Date.now(), checking: null };
    saveReadVersion += 1;
    saveOperation = operation;
    bindingNeedsReview = false;
    setSaving(true);
    showSaveProgress(operation, "正在提交保存任务…");
    settleSave(operation, async () => {
      let data;
      try { data = await postForm("/login-desktop/save", { ...payload, async_save: "1", request_id: id }); }
      catch (error) {
        if (error.payload?.operation_id && /^[A-Za-z0-9_-]{16,128}$/.test(error.payload.operation_id)) {
          operation.id = error.payload.operation_id;
          showSaveProgress(operation, "服务器已有正在处理的保存，正在检查它的结果；不会重新保存。");
          return observeSave(operation);
        }
        if (!error.bindingUncertain) throw error;
        showSaveProgress(operation, "保存提交没有返回完整回应，正在按任务编号核对；不会重复提交。");
        return observeSave(operation);
      }
      if (!pageActive) { const error = new Error("页面已离开"); error.saveSuspended = true; throw error; }
      if (data.ticket && data.ticket !== operation.ticket) throw saveUncertain("保存记录与当前工作区不一致，请重新核对。");
      if (data.operation_id && data.operation_id !== id) throw saveUncertain("服务器返回的保存编号不一致，请重新检查。");
      if (data.state === "running" || data.operation_id) return observeSave(operation);
      return data;
    });
  };
  saveCheckButton?.addEventListener("click", () => {
    const operation = saveOperation;
    if (!operation || operation.checking || !pageActive) return;
    setSaving(true);
    showSaveProgress(operation, "正在重新检查同一次保存，仅查询结果…");
    settleSave(operation, () => observeSave(operation));
  });
  document.querySelectorAll(".login-desktop-save").forEach((button) => {
    button.addEventListener("click", () => {
      if (button.disabled || !canUseWorkspace() || !pendingLogin()) return;
      if (!workspace.ticket) { setStatus("请先申请自己的登录工作区，完成登录后再保存。", "warning"); return; }
      startSave({ ticket: workspace.ticket, relogin_unique_id: button.dataset.reloginUniqueId || "", relogin_account_ref: button.dataset.reloginAccountRef || "", login_generation: button.dataset.loginGeneration || "" });
    });
  });

  document.querySelectorAll(".login-desktop-close").forEach((button) => {
    button.addEventListener("click", async () => {
      try {
        manualRequested = reviewing = false;
        const data = await postForm("/login-desktop/close");
        renderWorkspace(data.workspace);
      } catch (error) {
        setStatus(`关闭登录界面失败：${error.message}`, "danger");
      }
    });
  });

  document.querySelectorAll(".login-desktop-reset").forEach((button) => {
    button.addEventListener("click", async () => {
      try {
        manualRequested = reviewing = false;
        const data = await postForm("/login-desktop/reset");
        renderWorkspace(data.workspace);
      } catch (error) {
        setStatus(`结束登录流程失败：${error.message}`, "danger");
      }
    });
  });
  const startTimers = () => {
    window.clearInterval(heartbeatTimer);
    // The server lease lasts 180s. Renew every 30s, including the 120s grace
    // while hidden; frames and upstream status checks pause immediately.
    heartbeatTimer = window.setInterval(heartbeat, 30000);
  };
  let hiddenReleaseTimer = null, hiddenSince = 0;
  const scheduleHiddenRelease = () => {
    window.clearTimeout(hiddenReleaseTimer);
    hiddenReleaseTimer = null;
    if (!pageActive || !hiddenSince || document.visibilityState !== "hidden" || bindingNeedsReview) return;
    hiddenReleaseTimer = window.setTimeout(releaseWorkspace, Math.max(0, 120000 - (Date.now() - hiddenSince)));
  };
  const releaseWorkspace = () => {
    if (handingOff || bindingBusy || bindingNeedsReview || !workspace.ticket || !["active", "queued"].includes(workspace.state)) return;
    const body = new FormData();
    body.set("csrf_token", csrfToken);
    body.set("ticket", workspace.ticket);
    if (!navigator.sendBeacon || !navigator.sendBeacon("/login-desktop/release", body)) {
      fetch("/login-desktop/release", { method: "POST", body, credentials: "same-origin", keepalive: true }).catch(() => {});
    }
    manualRequested = false;
    renderWorkspace(null);
    if (pageActive) setStatus("离开页面较久，登录窗口已关闭，请重新登录。", "warning");
  };
  const pauseReads = () => {
    lifecycleVersion += 1;
    window.clearTimeout(timer);
    statusController?.abort();
    publishWorkspace();
  };
  const checkOwnership = () => {
    resumeChecking = true;
    publishWorkspace();
    setStatus("正在重新检查工作区归属，请稍候…");
    pollStatus();
  };
  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState === "hidden") {
      if (!hiddenSince) hiddenSince = Date.now();
      pauseReads();
      scheduleHiddenRelease();
    } else {
      window.clearTimeout(hiddenReleaseTimer);
      hiddenReleaseTimer = null;
      hiddenSince = 0;
      checkOwnership();
    }
  });
  window.addEventListener("pagehide", () => {
    bindingResultVersion += 1;
    saveReadVersion += 1;
    saveOperation?.controller?.abort();
    saveOperation?.cancelWait?.();
    pageActive = false;
    pauseReads();
    window.clearInterval(heartbeatTimer);
    window.clearInterval(savingTimer);
    transientRequests.forEach((controller) => controller.abort());
    window.clearTimeout(hiddenReleaseTimer);
    hiddenReleaseTimer = null;
    hiddenSince = 0;
    if (!handingOff) releaseWorkspace();
  });
  window.addEventListener("pageshow", (event) => {
    if (!event.persisted) return;
    manualRequested = handingOff = false;
    pageActive = true;
    lifecycleVersion += 1;
    acquiringWorkspace = false;
    startTimers();
    if (saveOperation) showSaveUncertain(saveOperation, "页面已返回，请继续检查上一次保存的结果。");
    checkOwnership();
  });
  root.addEventListener("login-qr-redirect", () => {
    if (!canUseWorkspace() || !workspace.active || !workspace.ticket || reviewing) return;
    identifyingTicket = workspace.ticket;
    if (statusPolling) statusAgain = true;
    else scheduleStatus(100);
  });
  startTimers();
  if (startRequested && browserOpen) openManual();
  else pollStatus();
})();

