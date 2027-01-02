(() => {
  const layout = document.querySelector("[data-settings-tabs]");
  if (!layout) return;
  const nav = layout.querySelector(".settings-nav");
  const content = layout.querySelector(".settings-panels");
  const back = layout.querySelector("[data-settings-back]");
  if (!nav || !content || !back) return;
  const overviewMode = window.matchMedia("(max-width: 1100px)");
  const links = [...nav.querySelectorAll("a")];
  const panels = [...content.querySelectorAll("section.settings-section")];
  const select = () => {
    const requested = window.location.hash.slice(1)
      || new URLSearchParams(window.location.search).get("_anchor");
    const panelId = requested === "password" ? "system" : requested;
    const matched = panels.find((panel) => panel.id === panelId);
    const selected = matched || (overviewMode.matches ? null : panels[0]);
    nav.hidden = overviewMode.matches && Boolean(selected);
    content.hidden = !selected;
    back.hidden = !nav.hidden;
    panels.forEach((panel) => { panel.hidden = panel !== selected; });
    links.forEach((link) => {
      const active = link.hash === `#${selected?.id}`;
      link.classList.toggle("active", active);
      if (active) link.setAttribute("aria-current", "location");
      else link.removeAttribute("aria-current");
    });
    return selected;
  };
  const navigate = (event, hash) => {
    if (event.button !== 0 || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
    event.preventDefault();
    const previous = panels.find((panel) => !panel.hidden);
    const url = new URL(window.location.href);
    url.searchParams.delete("_anchor");
    url.hash = hash;
    if (url.href !== window.location.href) window.history.pushState(null, "", url);
    const selected = select();
    const destination = selected?.querySelector("h2")
      || links.find((link) => link.hash === `#${previous?.id}`) || links[0];
    if (destination) {
      if (selected) destination.tabIndex = -1;
      destination.focus({ preventScroll: true });
    }
    window.scrollTo(0, 0);
  };
  links.forEach((link) => link.addEventListener("click", (event) => navigate(event, link.hash)));
  back.addEventListener("click", (event) => navigate(event, ""));
  window.addEventListener("hashchange", select);
  window.addEventListener("popstate", select);
  overviewMode.addEventListener("change", select);
  select();
})();

// Query-based positioning avoids fragment-encoding bugs in mobile redirects.
(() => {
  const position = () => {
    const anchor = new URLSearchParams(window.location.search).get("_anchor") || window.location.hash.slice(1);
    if (!anchor) return;
    const target = document.getElementById(anchor);
    if (target) {
      if (target.matches("details")) target.open = true;
      for (let parent = target.parentElement; parent; parent = parent.parentElement) {
        if (parent.matches("details")) parent.open = true;
      }
      (target.closest("[data-settings-tabs]") || target).scrollIntoView({ block: "start" });
    }
  };
  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", position, { once: true });
  } else {
    position();
  }
})();

(() => {
  const forms = document.querySelectorAll("form[data-ajax-submit]");
  if (!forms.length) return;

  const setFeedback = (node, level, message) => {
    if (!node) return;
    node.hidden = false;
    node.className = `flash flash-${level}`;
    node.textContent = message;
    node.setAttribute("tabindex", "-1");
    node.scrollIntoView({ block: "nearest", behavior: "smooth" });
    node.focus({ preventScroll: true });
  };

  const feedbackMessageFor = (response) => {
    if (response.status === 401 || response.redirected) {
      return "登录状态已失效，请重新登录后重试。";
    }
    if (response.status === 403) {
      return "会话已失效或请求校验失败，请刷新页面后重试。";
    }
    return `请求失败（HTTP ${response.status}），请检查后重试。`;
  };

  forms.forEach((form) => {
    form.addEventListener("submit", async (event) => {
      event.preventDefault();
      const feedback = form.querySelector("[data-form-feedback]")
        || document.getElementById("notify-feedback");
      const submit = form.querySelector('button[type="submit"]');
      const buttons = document.querySelectorAll("form[data-ajax-submit] button[type=submit]");
      buttons.forEach((button) => { button.disabled = true; });
      setFeedback(feedback, "info", "正在处理…");

      try {
        const response = await fetch(form.action, {
          method: "POST",
          body: new FormData(form),
          credentials: "same-origin",
          headers: { "X-Requested-With": "XMLHttpRequest" },
        });
        if (!response.ok) {
          setFeedback(feedback, "error", feedbackMessageFor(response));
          return;
        }
        if (!response.headers.get("content-type")?.includes("application/json")) {
          setFeedback(feedback, "error", "登录状态已失效，请刷新页面后重试。");
          return;
        }
        const result = await response.json();
        setFeedback(feedback, result.level || "info", result.message || "操作完成。");
      } catch {
        setFeedback(feedback, "error", "网络请求失败，请检查连接后重试。");
      } finally {
        buttons.forEach((button) => { button.disabled = false; });
      }
    });
  });
})();

(() => {
  const root = document.documentElement;
  const storageKey = "sparkflow-theme";
  const systemDark = window.matchMedia
    ? window.matchMedia("(prefers-color-scheme: dark)")
    : null;
  const systemTheme = () => (systemDark && systemDark.matches ? "dark" : "light");
  const applySystem = () => {
    root.dataset.theme = systemTheme();
    try { localStorage.removeItem(storageKey); } catch (e) {}
  };
  applySystem();
  if (systemDark) {
    if (typeof systemDark.addEventListener === "function") systemDark.addEventListener("change", applySystem);
    else if (typeof systemDark.addListener === "function") systemDark.addListener(applySystem);
  }
})();

(() => {
  const dialog = document.getElementById("confirm-dialog");
  if (!dialog) return;
  const title = document.getElementById("confirm-title");
  const message = document.getElementById("confirm-message");
  const accept = dialog.querySelector("[data-confirm-accept]");
  const cancel = dialog.querySelector("[data-confirm-cancel]");
  let pendingForm = null;
  let pendingLink = "";
  let pendingButton = null;

  const openDialog = (node) => {
    const source = node.closest("[data-confirm]") || node;
    title.textContent = source.dataset.confirmTitle || "确认操作";
    message.textContent =
      source.dataset.confirm ||
      "该操作会立即影响续火花任务，请确认是否继续。";
    const editWarning = window.sparkflowEditorWarning?.();
    if (editWarning) message.textContent += ` ${editWarning}`;
    accept.textContent = source.dataset.confirmAccept || "确认执行";
    accept.className =
      source.dataset.confirmTone === "primary"
        ? "button button-primary"
        : "button button-danger";
    dialog.showModal();
  };

  document.querySelectorAll("form[data-confirm]").forEach((form) => {
    form.addEventListener("submit", (event) => {
      event.preventDefault();
      pendingForm = form;
      pendingLink = "";
      pendingButton = null;
      openDialog(form);
    });
  });

  document.querySelectorAll("a[data-confirm]").forEach((link) => {
    link.addEventListener("click", (event) => {
      event.preventDefault();
      pendingForm = null;
      pendingLink = link.href;
      pendingButton = null;
      openDialog(link);
    });
  });

  document.querySelectorAll("button[data-confirm]").forEach((button) => {
    button.addEventListener(
      "click",
      (event) => {
        if (button.dataset.confirmApproved === "1") {
          delete button.dataset.confirmApproved;
          return;
        }
        event.preventDefault();
        event.stopImmediatePropagation();
        pendingForm = null;
        pendingLink = "";
        pendingButton = button;
        openDialog(button);
      },
      true,
    );
  });

  cancel.addEventListener("click", () => {
    pendingForm = null;
    pendingLink = "";
    pendingButton = null;
    dialog.close();
  });

  accept.addEventListener("click", () => {
    const form = pendingForm;
    const href = pendingLink;
    const button = pendingButton;
    pendingForm = null;
    pendingLink = "";
    pendingButton = null;
    dialog.close();
    if (form) {
      window.dispatchEvent(new Event("sparkflow:leave-approved"));
      const ev = new CustomEvent("sparkflow:form-confirmed", {
        detail: { form },
        cancelable: true,
      });
      window.dispatchEvent(ev);
      if (!ev.defaultPrevented) HTMLFormElement.prototype.submit.call(form);
    } else if (href) {
      window.dispatchEvent(new Event("sparkflow:leave-approved"));
      window.location.assign(href);
    } else if (button) {
      button.dataset.confirmApproved = "1";
      button.click();
    }
  });

  dialog.addEventListener("cancel", () => {
    pendingForm = null;
    pendingLink = "";
    pendingButton = null;
  });
})();

(() => {
  document.querySelectorAll("[data-segment-group]").forEach((group) => {
    const buttons = [...group.querySelectorAll("[data-segment-target]")];
    const owner = group.closest("[data-segment-owner]") || document;
    const panels = [...owner.querySelectorAll("[data-segment-panel]")];
    const activate = (name) => {
      buttons.forEach((button) => {
        const active = button.dataset.segmentTarget === name;
        button.classList.toggle("active", active);
        button.setAttribute("aria-selected", active ? "true" : "false");
      });
      panels.forEach((panel) => {
        panel.hidden = panel.dataset.segmentPanel !== name;
      });
    };
    buttons.forEach((button) => {
      button.addEventListener("click", () =>
        activate(button.dataset.segmentTarget),
      );
    });
    const initial =
      buttons.find((button) => button.classList.contains("active")) ||
      buttons[0];
    if (initial) activate(initial.dataset.segmentTarget);
  });
})();

(() => {
  const overviewRoots = document.querySelectorAll("[data-overview-root]");
  if (!overviewRoots.length) return;
  let previousRunning = null;
  let timer = null;

  const formatTime = (raw) => {
    if (!raw) return "-";
    const parsed = new Date(raw);
    if (Number.isNaN(parsed.getTime())) return raw;
    return new Intl.DateTimeFormat("zh-CN", {
      month: "2-digit",
      day: "2-digit",
      hour: "2-digit",
      minute: "2-digit",
      hour12: false,
    }).format(parsed);
  };

  const setText = (selector, value) => {
    document.querySelectorAll(selector).forEach((node) => {
      node.textContent = String(value ?? "");
    });
  };

  const updateTaskBanner = (task) => {
    document.querySelectorAll("[data-task-banner]").forEach((banner) => {
      banner.className = "status-banner";
      if (task.running) {
        banner.classList.add("warning");
        banner.querySelector("[data-task-text]").textContent =
          `发送任务运行中，已运行约 ${task.ageSeconds || 0} 秒`;
      } else if (task.stale) {
        banner.classList.add("info");
        banner.querySelector("[data-task-text]").textContent =
          "检测到过期任务锁，下次启动任务时会自动清理";
      } else {
        banner.classList.add("success");
        banner.querySelector("[data-task-text]").textContent =
          "当前没有发送任务运行";
      }
    });
  };

  const updateTodaySummary = (summary) => {
    const confirmed = Number(summary.confirmed) || 0;
    const pageEcho = Number(summary.pageEcho) || 0;
    const receiptOnly = Number(summary.receiptOnly) || 0;
    const unconfirmed = Number(summary.unconfirmed) || 0;
    const failed = Number(summary.failed) || 0;
    const blocked = Number(summary.blocked) || 0;
    const attention = Number(summary.attention) || 0;
    const pending = (Number(summary.pending) || 0) + (Number(summary.unprocessed) || 0);
    const total = Number(summary.total) || 0;
    const enabledAccounts = Number(summary.enabledAccounts) || 0;
    const needsReview = attention > 0 || pageEcho > 0 || receiptOnly > 0;
    const state = needsReview ? "attention" : "good";
    const iconName = needsReview ? "triangle-alert" : "circle-check";
    const text = `今日结论：强确认 ${confirmed} · 弱证据（仅页面回显 ${pageEcho} · 仅回执未确认 ${receiptOnly}） · 待核验 ${unconfirmed} · 失败 ${failed} · 受账号阻断 ${blocked} · 待发送 ${pending}（共 ${total} 个目标，${enabledAccounts} 个启用账号）`;

    document.querySelectorAll("[data-today-summary]").forEach((node) => {
      node.dataset.summaryState = state;
      node.classList.toggle("good", state === "good");
      const textNode = node.querySelector("[data-today-summary-text]");
      if (textNode) textNode.textContent = text;
      const icon = node.querySelector("[data-today-summary-icon]");
      if (icon && icon.getAttribute("data-lucide") !== iconName) {
        const glyph = document.createElement("i");
        glyph.dataset.todaySummaryIcon = "";
        glyph.dataset.lucide = iconName;
        icon.replaceWith(glyph);
      }
    });
    if (window.lucide) window.lucide.createIcons({ attrs: { "aria-hidden": "true" } });
  };

  const updateAccounts = (accounts) => {
    accounts.forEach((account) => {
      const selector = `[data-account-overview="${CSS.escape(account.uniqueId)}"]`;
      document.querySelectorAll(selector).forEach((row) => {
        row.dataset.accountState = account.state;
        row.querySelectorAll("[data-account-confirmed]").forEach((node) => {
          node.textContent = account.confirmed;
        });
        row.querySelectorAll("[data-account-attention]").forEach((node) => {
          node.textContent = account.attention;
          const chip = node.closest(".pill");
          if (chip && row.matches("a")) chip.hidden = !account.attention;
        });
        row.querySelectorAll("[data-account-pending]").forEach((node) => {
          node.textContent = account.pending;
          const chip = node.closest(".pill");
          if (chip && row.matches("a")) chip.hidden = !account.pending;
        });
        const strongCount = account.confirmed || 0;
        const weakCount = (account.pageEcho || 0) + (account.receiptOnly || 0);
        const accountTotal = account.total || 0;
        // Multiply before dividing so this matches the template's half-up maths,
        // and derive the weak segment as the remainder so the two segments can
        // never add up to more than 100%.
        const strongPct = accountTotal
          ? Math.round((strongCount * 100) / accountTotal)
          : 0;
        const sentPct = accountTotal
          ? Math.round(((strongCount + weakCount) * 100) / accountTotal)
          : 0;
        const weakPct = sentPct - strongPct;
        row.querySelectorAll("[data-account-progress]").forEach((node) => {
          node.style.width = `${strongPct}%`;
        });
        row.querySelectorAll("[data-account-progress-echo]").forEach((node) => {
          node.style.width = `${weakPct}%`;
        });
        row.querySelectorAll("[data-account-progress-text]").forEach((node) => {
          node.textContent = `已发送 ${strongCount + weakCount}/${accountTotal} · 强确认 ${strongCount}`;
        });
      });
    });
  };

  const updateActions = (summary, running) => {
    const counts = {
      attention: summary.attention,
      pending: summary.pending + summary.unprocessed,
      manualFailed: summary.manualFailed,
      manualUnsent: summary.manualUnsent,
      total: summary.total,
    };
    document.querySelectorAll("[data-action-count-source]").forEach((button) => {
      const count = counts[button.dataset.actionCountSource] || 0;
      button.disabled = running || count <= 0;
      const countNode = button.querySelector("[data-action-count]");
      if (countNode) countNode.textContent = count;
    });
    document.querySelectorAll("[data-disable-while-running]").forEach((button) => {
      if (!button.dataset.actionCountSource) {
        button.disabled = running;
      }
    });
  };

  const render = (data) => {
    const summary = data.summary || {};
    const task = data.task || {};
    updateTaskBanner(task);
    updateTodaySummary(summary);
    setText("[data-overview-value='total']", summary.total || 0);
    setText("[data-overview-value='confirmed']", summary.confirmed || 0);
    setText(
      "[data-overview-value='sentTotal']",
      (summary.confirmed || 0) + (summary.pageEcho || 0) + (summary.receiptOnly || 0),
    );
    setText("[data-overview-value='pageEcho']", summary.pageEcho || 0);
    setText("[data-overview-value='receiptOnly']", summary.receiptOnly || 0);
    setText("[data-overview-value='attention']", summary.attention || 0);
    setText(
      "[data-overview-value='pending']",
      (summary.pending || 0) + (summary.unprocessed || 0),
    );
    setText("[data-overview-value='remaining']", summary.remaining || 0);
    const strongCount = summary.confirmed || 0;
    const weakCount = (summary.pageEcho || 0) + (summary.receiptOnly || 0);
    const totalCount = summary.total || 0;
    // Same half-up maths and remainder rule as the server-rendered template.
    const strongPct = totalCount
      ? Math.round((strongCount * 100) / totalCount)
      : 0;
    const sentPct = totalCount
      ? Math.round(((strongCount + weakCount) * 100) / totalCount)
      : 0;
    const weakPct = sentPct - strongPct;
    setText(
      "[data-overview-value='progress']",
      `${strongCount + weakCount}/${totalCount}`,
    );
    setText(
      "[data-overview-value='progressPercent']",
      `${sentPct}%`,
    );
    setText("[data-overview-value='weakSent']", weakCount);
    const remaining = Math.max(0, totalCount - strongCount - weakCount);
    document.querySelectorAll("[data-overview-headline]").forEach((node) => {
      node.textContent = !totalCount
        ? "还没有发送目标"
        : remaining
          ? `今天还有 ${remaining} 个目标未确认发送`
          : weakCount
            ? "今日发送记录待核验"
            : "今日目标均已确认发送";
    });
    const attentionCount = summary.attention || 0;
    document.querySelectorAll("[data-attention-callout]").forEach((node) => {
      node.hidden = attentionCount <= 0;
    });
    document.querySelectorAll("[data-nav-attention]").forEach((node) => {
      node.textContent = attentionCount;
      node.hidden = attentionCount <= 0;
    });
    document.querySelectorAll("[data-overview-badge]").forEach((node) => {
      node.style.setProperty("--strong-pct", `${strongPct}%`);
      node.style.setProperty("--weak-pct", `${weakPct}%`);
      node.style.setProperty(
        "--ring-gap",
        strongPct && weakPct ? "0.6%" : "0%",
      );
    });
    setText(
      "[data-overview-value='lastConfirmedAt']",
      formatTime(summary.lastConfirmedAt),
    );
    setText(
      "[data-overview-value='nextTriggerAt']",
      data.schedule?.unified ? data.schedule.nextTriggerDisplay : formatTime(data.schedule?.nextTriggerAt),
    );
    setText(
      "[data-overview-value='scheduleLabel']",
      data.schedule?.label || "-",
    );
    const remainingForNext = data.schedule?.remainingTargets || 0;
    setText(
      "[data-overview-value='nextTriggerHint']",
      data.schedule?.hasWorkNextTrigger
        ? `仍有 ${remainingForNext} 个待发送目标`
        : data.schedule?.unified ? "当前没有可排队的目标" : "当前没有待发送目标，下一次触发不会实际发送",
    );
    updateAccounts(data.accounts || []);
    updateActions(summary, Boolean(task.running));

    if (previousRunning === true && !task.running) {
      document
        .querySelectorAll("[data-refresh-notice]")
        .forEach((node) => node.classList.add("visible"));
    }
    previousRunning = Boolean(task.running);
    document.querySelectorAll("[data-overview-live-state]").forEach((node) => {
      node.textContent = "实时";
      node.classList.remove("poll-stale");
    });
  };

  let refreshing = false;
  let refreshController = null;
  const refresh = async () => {
    if (document.visibilityState !== "visible" || refreshing) return;
    refreshing = true;
    refreshController = new AbortController();
    const deadline = window.setTimeout(() => refreshController.abort(), 10000);
    try {
      const response = await fetch("/api/ops/overview", {
        credentials: "same-origin",
        headers: { Accept: "application/json" },
        cache: "no-store",
        signal: refreshController.signal,
      });
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      render(await response.json());
    } catch {
      document.querySelectorAll("[data-overview-live-state]").forEach((node) => {
        node.textContent = "更新延迟";
        node.classList.add("poll-stale");
      });
    } finally { window.clearTimeout(deadline); refreshing = false; }
  };

  document.querySelectorAll("[data-refresh-page]").forEach((button) => {
    button.addEventListener("click", () => window.location.reload());
  });
  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState === "visible") refresh();
  });
  refresh();
  timer = window.setInterval(refresh, 10000);
  window.addEventListener("pagehide", () => {
    window.clearInterval(timer);
    if (refreshController) refreshController.abort();
  });
})();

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

(() => {
  const parseJson = (id, fallback = []) => {
    try { return JSON.parse(document.getElementById(id)?.textContent || JSON.stringify(fallback)); }
    catch { return fallback; }
  };
  const cleanPickerLabel = (value) => {
    const s = String(value || '').replace(/[\uE000-\uF8FF\u{F0000}-\u{10FFFF}\uFFFD\u200B\uFEFF]/gu, '').trim();
    return s || (value ? '好友(表情昵称)' : '');
  };
  const delay = (ms) => new Promise((resolve) => window.setTimeout(resolve, ms));

  const refreshController = ({ button, status, url, csrf, apply, progress, autoCheck = true }) => {
    const jobUrl = (suffix) => {
      const boundary = url.search(/[?#]/);
      return boundary < 0 ? `${url}/${suffix}`
        : `${url.slice(0, boundary)}/${suffix}${url.slice(boundary)}`;
    };
    let pending = null, checkAgain = false, stopped = false, version = 0;
    const requests = new Set();
    const initialStatus = String(status?.textContent || "").trim();
    let lastSuccess = "";
    const rememberPrevious = (value) => {
      if (!value) return;
      const incoming = Date.parse(value), current = Date.parse(lastSuccess);
      if (!lastSuccess || (Number.isFinite(incoming) && Number.isFinite(current) && incoming > current)) lastSuccess = value;
    };
    const show = (message, preservePrevious = false) => {
      if (!status) return;
      status.textContent = message;
      if (preservePrevious) {
        const detail = document.createElement("span");
        detail.className = "friend-picker-last-refresh";
        detail.textContent = lastSuccess ? `上次成功刷新：${lastSuccess}` : initialStatus || "尚未成功读取列表";
        status.append(" ", detail);
      }
    };
    const request = async (path, body) => {
      const controller = new AbortController();
      requests.add(controller);
      const timeout = window.setTimeout(() => controller.abort(), 12000);
      try {
        const response = await fetch(path, {
          method: body ? "POST" : "GET", ...(body ? { body } : {}),
          credentials: "same-origin", cache: "no-store", signal: controller.signal,
        });
        if (response.status === 401 || response.redirected) {
          const error = new Error("登录状态已失效，请重新登录平台后再检查。");
          error.known = true;
          throw error;
        }
        if (response.status === 403 || response.status === 404) {
          const error = new Error("账号已移除或权限已变化，请重新打开账号页核对。");
          error.known = true;
          throw error;
        }
        const data = await response.json();
        if (!response.ok || data.ok === false) {
          const label = data.categoryLabel ? `（${data.categoryLabel}）` : "";
          const error = new Error(`${data.error || `请求失败（${response.status}）`}${label}`);
          error.known = response.status < 500;
          error.previousUpdatedAt = data.previousUpdatedAt;
          throw error;
        }
        return data;
      } finally {
        window.clearTimeout(timeout);
        requests.delete(controller);
      }
    };
    const execute = async (start) => {
      const heldVersion = version;
      if (button) { button.disabled = true; button.setAttribute("aria-busy", "true"); }
      let started = false;
      try {
        let job = await request(jobUrl("status"));
        if (stopped || heldVersion !== version) return { ok: false, pending: true, started, message: "页面已关闭，未继续检查" };
        if (start && job.state !== "running" && !checkAgain) {
          show("正在启动刷新…");
          const body = new FormData();
          body.set("csrf_token", csrf);
          const data = await request(jobUrl("async"), body);
          job = data.job || data;
          started = true;
        }
        const deadline = Date.now() + 360000;
        while (job.state === "running") {
          started = true;
          if (stopped || heldVersion !== version) return { ok: false, pending: true, started, message: "页面已关闭，未继续检查" };
          show(progress(job));
          if (Date.now() >= deadline) {
            checkAgain = true;
            const message = "暂时未收到最终结果，后台可能仍在处理。请稍后点刷新重新检查；当前选择已保留。";
            show(message, true);
            return { ok: false, pending: true, started, message };
          }
          await delay(2000);
          if (stopped || heldVersion !== version) return { ok: false, pending: true, started, message: "页面已关闭，未继续检查" };
          job = await request(jobUrl("status"));
        }
        if (stopped || heldVersion !== version) return { ok: false, pending: true, started, message: "页面已关闭，未继续检查" };
        if (job.state === "done") {
          checkAgain = false;
          lastSuccess = job.updatedAt || lastSuccess;
          apply(job);
          const message = job.message || "列表已刷新，当前选择已保留。";
          show(message);
          return { ok: true, started, message };
        }
        if (job.state === "failed") {
          rememberPrevious(job.previousUpdatedAt);
          checkAgain = false;
          const error = new Error(job.error || "未能完成刷新，请稍后重试。");
          error.known = true;
          throw error;
        }
        checkAgain = false;
        if (start) {
          const message = "当前没有运行中的刷新任务，可以再点一次刷新。";
          show(message, true);
          return { ok: false, started, message };
        }
        return { ok: true, started, message: "已检查当前状态" };
      } catch (error) {
        if (stopped || heldVersion !== version) return { ok: false, pending: true, started, message: "页面已关闭，未继续检查" };
        rememberPrevious(error.previousUpdatedAt);
        checkAgain = !error.known;
        const message = error.known
          ? `刷新未完成：${error.message}`
          : "暂时未收到刷新结果，后台可能仍在处理。请稍后点刷新重新检查；当前选择已保留。";
        show(message, true);
        return { ok: false, pending: !error.known, started, message };
      } finally {
        if (button) { button.disabled = false; button.removeAttribute("aria-busy"); }
      }
    };
    const run = (start = true) => {
      if (stopped) return Promise.resolve({ ok: false, pending: true, message: "页面已关闭" });
      if (pending) return start ? pending.then((result) => result.started ? result : run(true)) : pending;
      pending = execute(start).finally(() => { pending = null; });
      return pending;
    };
    button?.addEventListener("click", () => run(true));
    window.addEventListener("pagehide", () => {
      stopped = true;
      version += 1;
      requests.forEach((controller) => controller.abort());
    });
    window.addEventListener("pageshow", (event) => {
      if (event.persisted) {
        stopped = false;
        const heldVersion = version;
        Promise.resolve(pending).then(() => {
          if (!stopped && heldVersion === version) run(false);
        });
      }
    });
    if (autoCheck) run(false);
    return run;
  };

  // Two pickers in one account share a single read, never a browser refresh.
  const cacheReads = new Map();
  const cacheControllers = new Set();
  let cacheStopped = false;
  window.addEventListener("pagehide", () => {
    cacheStopped = true;
    cacheControllers.forEach((controller) => controller.abort());
    cacheReads.clear();
  });
  window.addEventListener("pageshow", () => { cacheStopped = false; });
  const readCache = (url) => {
    if (cacheReads.has(url)) return cacheReads.get(url);
    const controller = new AbortController();
    cacheControllers.add(controller);
    const timeout = window.setTimeout(() => controller.abort(), 12000);
    const pending = (async () => {
      const response = await fetch(url, {credentials: "same-origin", cache: "no-store", signal: controller.signal});
      // Defer immediate HTTP errors by one task so both visible pickers share
      // the same failed request before the retryable promise is discarded.
      if (response.status !== 200 || response.redirected) {
        await new Promise((resolve) => window.setTimeout(resolve, 0));
      }
      if (response.status === 401 || response.redirected) {
        throw new Error("控制台登录状态已失效，请重新登录控制台后重试。当前选择已保留。");
      }
      if (response.status === 403) {
        throw new Error("当前账号的访问权限已变化，请重新打开账号页核对。当前选择已保留。");
      }
      if (response.status >= 500) {
        throw new Error("服务暂时不可用，请稍后重试。当前选择已保留。");
      }
      if (response.status !== 200) {
        throw new Error("列表暂时无法加载，请稍后重试。当前选择已保留。");
      }
      if (!response.headers.get("content-type")?.toLowerCase().includes("application/json")) {
        throw new Error("列表响应不是有效的 JSON，当前选择已保留。");
      }
      let result;
      try {
        result = await response.json();
      } catch {
        throw new Error("列表响应不是有效的 JSON，当前选择已保留。");
      }
      if (!result || Array.isArray(result) || typeof result !== "object") {
        throw new Error("列表响应不是有效的 JSON，当前选择已保留。");
      }
      return result;
    })().catch((error) => {
      if (cacheReads.get(url) === pending) cacheReads.delete(url);
      throw error;
    }).finally(() => {
      window.clearTimeout(timeout);
      cacheControllers.delete(controller);
    });
    cacheReads.set(url, pending);
    return pending;
  };
  const mountCache = (picker, apply) => {
    const url = picker.dataset.cacheUrl;
    if (!url) return () => {};
    const message = document.createElement("p"), retry = document.createElement("button");
    message.className = "notice-inline";
    message.dataset.cacheState = "";
    message.setAttribute("role", "status");
    retry.type = "button";
    retry.className = "button button-quiet button-sm";
    retry.textContent = "重新加载列表";
    let superseded = false, loading = false;
    const load = async () => {
      if (superseded || loading || cacheStopped) return;
      loading = true;
      message.textContent = "正在加载已缓存的列表…";
      picker.append(message);
      try {
        const data = await readCache(url);
        if (!superseded && !cacheStopped) apply(data);
        message.remove();
      } catch (error) {
        if (!superseded && !cacheStopped) {
          message.textContent = error.name === "AbortError" ? "列表加载超时，当前选择已保留。" : error.message;
          message.append(" ", retry);
        }
      } finally { loading = false; }
    };
    retry.addEventListener("click", load);
    window.addEventListener("pageshow", (event) => { if (event.persisted && !superseded) load(); });
    load();
    return () => { superseded = true; message.remove(); };
  };
  const pageControls = (list) => {
    const more = document.createElement("button");
    more.type = "button";
    more.className = "button button-quiet button-sm";
    more.dataset.pickerMore = "";
    more.hidden = true;
    list.after(more);
    return more;
  };

  const initializeWhenVisible = (picker, initialize) => {
    const folds = [];
    for (let node = picker.parentElement; node; node = node.parentElement) {
      if (node.tagName === "DETAILS") folds.push(node);
    }
    const check = () => { if (folds.every((fold) => fold.open)) initialize(); };
    folds.forEach((fold) => fold.addEventListener("toggle", check));
    check();
  };

  document.addEventListener("friend-bindings", (event) => {
    const status = event.target.closest("details.fold")?.querySelector("[data-friend-bindings]");
    if (!status || !event.detail) return;
    status.textContent = event.detail.text || "";
    status.hidden = !event.detail.total;
    status.classList.toggle("warning", Boolean(event.detail.pending));
  });

  document.querySelectorAll(".friend-picker").forEach((picker) => {
    let refresh = null;
    const initialize = (autoCheck = true) => {
      if (refresh) return refresh;
      const recordKey = picker.dataset.recordKey || picker.dataset.accountId;
      const form = picker.closest("form");
      const textarea = form?.querySelector(".targets-textarea");
      const search = picker.querySelector(".friend-search-input");
      const list = picker.querySelector(".friend-picker-list");
      const summary = picker.querySelector(".friend-picker-summary");
      let friends = parseJson(`friends-cache-${recordKey}`);
      let labelByKey = Object.create(null);
      const applyLabels = (items) => {
        labelByKey = Object.create(null);
        if (Array.isArray(items)) {
          for (const it of items) {
            if (it && typeof it.key === "string") labelByKey[it.key] = String(it.label || it.key);
          }
        }
      };
      const isGroupTarget = (value) => /^群聊[:：]/.test(String(value || "").trim());
      let selected = new Set(parseJson(`selected-targets-${recordKey}`).filter((target) => !isGroupTarget(target)));
      let lastRender = "", searchTimer = null, visibleCount = 100;
      const more = pageControls(list);
      let finishCache = () => {};
      const updateSummary = () => { if (summary) summary.textContent = `已选 ${selected.size} 人`; };
      const render = () => {
        const query = String(search?.value || "").trim().toLowerCase();
        const all = [...new Set([...selected, ...friends])];
        const matches = all.filter((name) => name.toLowerCase().includes(query));
        const names = matches.slice(0, visibleCount);
        more.hidden = matches.length <= visibleCount;
        more.textContent = `再显示 ${Math.min(100, Math.max(0, matches.length - visibleCount))} 人（共 ${matches.length} 人）`;
        updateSummary();
        const signature = JSON.stringify([names, names.map((name) => selected.has(name))]);
        if (signature === lastRender) return;
        lastRender = signature;
        list.textContent = "";
        if (!names.length) {
          const empty = document.createElement("div");
          empty.className = "friend-picker-empty";
          empty.textContent = all.length ? "没有匹配的好友。" : "点击“刷新好友列表”后再选择目标。";
          list.appendChild(empty);
          return;
        }
        const fragment = document.createDocumentFragment();
        names.forEach((name) => {
          const label = document.createElement("label");
          label.className = `friend-option${selected.has(name) ? " selected" : ""}`;
          const text = document.createElement("span");
          text.textContent = labelByKey[name] || cleanPickerLabel(name);
          const checkbox = document.createElement("input");
          checkbox.type = "checkbox";
          checkbox.checked = selected.has(name);
          checkbox.addEventListener("change", () => {
            if (checkbox.checked) selected.add(name);
            else selected.delete(name);
            if (textarea) textarea.value = [...selected].join("\n");
            label.classList.toggle("selected", checkbox.checked);
            updateSummary();
            lastRender = "";
          });
          label.append(text, checkbox);
          fragment.appendChild(label);
        });
        list.appendChild(fragment);
      };
      textarea?.addEventListener("input", () => {
        selected = new Set(String(textarea.value || "").replaceAll(",", "\n").split(/\r?\n/).map((item) => item.trim()).filter((item) => item && !isGroupTarget(item)));
        render();
      });
      search?.addEventListener("input", () => {
        window.clearTimeout(searchTimer);
        visibleCount = 100;
        searchTimer = window.setTimeout(render, 80);
      });
      more.addEventListener("click", () => { visibleCount += 100; render(); });
      search?.addEventListener("keydown", (event) => { if (event.key === "Enter") event.preventDefault(); });
      render();
      refresh = refreshController({
        button: picker.querySelector(".friend-refresh-button"), status: picker.querySelector(".friend-picker-status"),
        url: picker.dataset.refreshUrl, csrf: picker.dataset.csrfToken,
        apply: (job) => {
          finishCache();
          friends = job.friends || friends;
          applyLabels(job.friendItems);
          picker.dispatchEvent(new CustomEvent("friend-bindings", {bubbles: true, detail: job.identity?.bindings}));
          render();
        },
        progress: (job) => job.stage === "collecting" ? `正在读取好友列表…已采集 ${job.collected || 0} 个` : "正在启动并读取好友列表…",
        autoCheck,
      });
      finishCache = mountCache(picker, (data) => { friends = data.friends || []; applyLabels(data.friendItems); render(); });
      return refresh;
    };
    picker.refreshFriends = () => initialize(false)(true);
    initializeWhenVisible(picker, initialize);
  });

  const batchButton = document.querySelector("[data-refresh-all-friends]");
  const batchSummary = document.querySelector("[data-refresh-all-friends-summary]");
  batchButton?.addEventListener("click", async () => {
    const pickers = [...document.querySelectorAll(".friend-picker")];
    if (!pickers.length) {
      if (batchSummary) { batchSummary.hidden = false; batchSummary.textContent = "还没有账号，请先完成登录绑定。"; }
      return;
    }
    const results = [];
    batchButton.disabled = true;
    if (batchSummary) { batchSummary.hidden = false; batchSummary.textContent = `正在刷新 ${pickers.length} 个账号…`; }
    try {
      for (const picker of pickers) {
        if (typeof picker.refreshFriends === "function") results.push(await picker.refreshFriends());
      }
    } finally { batchButton.disabled = false; }
    if (!batchSummary) return;
    const ok = results.filter((item) => item.ok).length;
    const pending = results.filter((item) => item.pending).length;
    const failed = results.filter((item) => !item.ok && !item.pending);
    batchSummary.textContent = failed.length || pending
      ? `成功 ${ok} 个，待核对 ${pending} 个，未完成 ${failed.length} 个。${failed.map((item) => item.message).join("；")}`
      : `全部成功（${ok} 个账号）`;
  });

  document.querySelectorAll(".group-picker").forEach((picker) => {
    let refresh = null;
    const initialize = () => {
      if (refresh) return refresh;
      const recordKey = picker.dataset.recordKey || picker.dataset.accountId;
      const list = picker.querySelector(".group-picker-list");
      const editor = picker.closest(".group-target-editor");
      const bindings = parseJson(`group-bindings-${recordKey}`, {});
      let groups = parseJson(`groups-cache-${recordKey}`);
      const selected = new Set(Object.values(bindings).map(String));
      const names = new Map(Object.entries(bindings).map(([target, conversationId]) => [String(conversationId), target.replace(/^群聊[:：]/, "")]));
      const search = document.createElement("input");
      search.type = "search";
      search.className = "friend-search-input group-search-input";
      search.placeholder = "搜索群名或编号";
      search.setAttribute("aria-label", "搜索群名或编号");
      const summary = document.createElement("p");
      summary.className = "friend-picker-summary";
      const submittedSelection = document.createElement("div");
      submittedSelection.hidden = true;
      list.before(search, summary, submittedSelection);
      let searchTimer = null, visibleCount = 100;
      const more = pageControls(list);
      let finishCache = () => {};
      const updateSummary = () => {
        summary.textContent = `已选 ${selected.size} 个群`;
        submittedSelection.textContent = "";
        [...selected].sort().forEach((conversationId) => {
          const input = document.createElement("input");
          input.type = "hidden";
          input.name = "group_bind";
          input.value = conversationId;
          submittedSelection.appendChild(input);
        });
      };
      const render = () => {
        list.textContent = "";
        updateSummary();
        const known = new Map();
        groups.forEach((group) => {
          const conversationId = String(group.conversationId || "");
          if (!conversationId) return;
          names.set(conversationId, String(group.name || "未命名群"));
          known.set(conversationId, {name: names.get(conversationId), conversationId});
        });
        const available = new Set(known.keys());
        selected.forEach((conversationId) => {
          if (!known.has(conversationId)) known.set(conversationId, {name: names.get(conversationId) || "已选群", conversationId});
        });
        const query = search.value.trim().toLowerCase();
        const fragment = document.createDocumentFragment();
        const matches = [...known.values()].filter((group) => !query || `${group.name} ${group.conversationId}`.toLowerCase().includes(query));
        more.hidden = matches.length <= visibleCount;
        more.textContent = `再显示 ${Math.min(100, Math.max(0, matches.length - visibleCount))} 个群（共 ${matches.length} 个群）`;
        matches.slice(0, visibleCount).forEach((group) => {
          const label = document.createElement("label"), box = document.createElement("input"), text = document.createElement("span");
          box.type = "checkbox";
          box.dataset.groupChoice = "";
          box.value = group.conversationId;
          box.checked = selected.has(group.conversationId);
          text.textContent=`${group.name}（${String(group.conversationId)}）`;
          if (!available.has(group.conversationId)) {
            const note = document.createElement("small");
            note.textContent = "本次未读取到，已保留选择；可取消";
            text.append(" ", note);
          }
          box.addEventListener("change", () => {
            if (box.checked) selected.add(group.conversationId);
            else selected.delete(group.conversationId);
            updateSummary();
          });
          label.append(box, text);
          fragment.appendChild(label);
        });
        list.appendChild(fragment);
        if (!list.childElementCount) {
          const empty = document.createElement("p");
          empty.className = "friend-picker-empty";
          empty.textContent = query ? "没有匹配的群。" : "刷新群列表后，可以选择需要发送的群。";
          list.appendChild(empty);
        }
      };
      search.addEventListener("input", () => {
        window.clearTimeout(searchTimer);
        visibleCount = 100;
        searchTimer = window.setTimeout(render, 80);
      });
      more.addEventListener("click", () => { visibleCount += 100; render(); });
      search.addEventListener("keydown", (event) => { if (event.key === "Enter") event.preventDefault(); });
      render();
      refresh = refreshController({
        button: editor?.querySelector(".group-refresh-button"), status: editor?.querySelector("[data-group-status]"),
        url: picker.dataset.refreshUrl, csrf: picker.dataset.csrfToken,
        apply: (job) => {
          finishCache();
          groups = job.groups || groups;
          const notices = picker.querySelector(".group-picker-notices");
          if (notices) {
            notices.textContent = "";
            (job.targets || []).filter((target) => target.status !== "ok").forEach((target) => {
              const pill = document.createElement("span");
              pill.className = `pill ${target.status === "missing" ? "danger" : "warning"}`;
              pill.textContent = target.status === "missing" ? "未找到此群" : `已改名为 ${target.name || ""}`;
              notices.appendChild(pill);
            });
          }
          render();
        },
        progress: () => "正在读取群列表…当前选择已保留。",
      });
      finishCache = mountCache(picker, (data) => { groups = data.groups || []; render(); });
      return refresh;
    };
    initializeWhenVisible(picker, initialize);
  });
})();

(() => {
  const renderAvailableIcons = () => {
    if (window.lucide) window.lucide.createIcons({ attrs: { "aria-hidden": "true" } });
  };
  window.addEventListener("DOMContentLoaded", renderAvailableIcons);
  document.querySelector("[data-icon-library]")?.addEventListener("load", renderAvailableIcons, {once: true});
  if (document.readyState !== "loading") renderAvailableIcons();
})();

// Chromium does not scroll a half-hidden item of a sideways-scrolling strip into view on Tab,
// and for a textarea it only reveals the caret line. Only for Tab: a click, a tap that opens the
// soft keyboard, or focus coming back to the window must not move the page.
(() => {
  let focusFromTab = false;
  document.addEventListener("keydown", (event) => { focusFromTab = event.key === "Tab"; }, true);
  document.addEventListener("pointerdown", () => { focusFromTab = false; }, true);
  window.addEventListener("blur", () => { focusFromTab = false; });
  document.addEventListener("focusin", (event) => {
    const item = event.target;
    if (!focusFromTab || !(item instanceof Element)) return;
    if (!item.matches("textarea") && !item.closest(".settings-nav, .segmented-control")) return;
    item.scrollIntoView({ block: "nearest", inline: "nearest" });
  });
})();

(() => {
  const form = document.querySelector("[data-schedule-preview-url]");
  if (!form) return;
  const button = form.querySelector("[data-schedule-preview]");
  const input = form.querySelector("input[name='daily_schedule']");
  const result = form.querySelector("[data-schedule-preview-result]");
  const csrf = form.querySelector("input[name='csrf_token']");
  if (!button || !input || !result) return;

  const appendLine = (text, className = "", icon = "") => {
    const line = document.createElement("div");
    if (className) line.className = className;
    if (icon) {
      const glyph = document.createElement("i");
      glyph.dataset.lucide = icon;
      const copy = document.createElement("span");
      copy.textContent = text;
      line.append(glyph, copy);
    } else {
      line.textContent = text;
    }
    result.appendChild(line);
  };

  const render = (data) => {
    result.hidden = false;
    result.textContent = "";
    if (!data || data.ok !== true) {
      appendLine(`无法解析：${(data && data.error) || "格式不正确"}`, "schedule-preview-error");
      return;
    }
    appendLine(`将生效为：${data.label}`);
    appendLine(`下一次触发：${data.nextTriggerDisplay || "-"}`);
    appendLine(`一轮预计耗时（估算）：${data.estimatedRunDisplay || "-"}`);
    appendLine(`当前目标数：${data.targetCount || 0}`);
    const warnings = data.warnings || [];
    warnings.forEach((text) => {
      appendLine(text, "notice-inline warning", "triangle-alert");
    });
    if (warnings.length && window.lucide) {
      window.lucide.createIcons({ attrs: { "aria-hidden": "true" } });
    }
  };

  button.addEventListener("click", async () => {
    button.disabled = true;
    result.hidden = false;
    result.textContent = "正在校验…";
    try {
      const body = new FormData();
      body.set("csrf_token", csrf ? csrf.value : "");
      body.set("daily_schedule", input.value);
      const response = await fetch(form.dataset.schedulePreviewUrl, {
        method: "POST",
        body,
        credentials: "same-origin",
      });
      if (response.status === 401 || response.redirected) {
        result.textContent = "控制台登录已失效，请重新登录后预览；配置尚未保存。";
      } else if (response.status === 403) {
        result.textContent = "页面已过期或没有权限，请刷新页面后重试；配置尚未保存。";
      } else if (response.status >= 500) {
        result.textContent = "服务器暂时不可用，请稍后重试；配置尚未保存。";
      } else if (!response.ok) {
        result.textContent = "预览失败：请求未被接受，请刷新页面后重试；配置尚未保存。";
      } else if (!response.headers.get("content-type")?.toLowerCase().includes("application/json")) {
        result.textContent = "预览失败：服务器返回了无法识别的内容；配置尚未保存。";
      } else {
        const data = await response.json().catch(() => null);
        if (!data || typeof data !== "object" || Array.isArray(data)) {
          result.textContent = "预览失败：服务器返回的数据无法解析；配置尚未保存。";
        } else {
          render(data);
        }
      }
    } catch {
      result.textContent = "预览失败：无法连接服务器，请检查网络后重试；配置尚未保存。";
    } finally {
      button.disabled = false;
    }
  });
})();

// Follow the saved generation only. Replacing the whole card would discard edits.
document.querySelectorAll("[data-login-card]").forEach((card) => {
  const {loginCard: ref, generation} = card.dataset;
  const get = (key) => card.querySelector("[data-" + key + "]");
  const button = get("retry-login");
  const badge = get("session-status");
  const note = (message) => {
    get("session-note").hidden = !message;
    get("session-hint").textContent = message || "";
  };
  const show = (text, tone) => {
    badge.textContent = text;
    badge.className = "pill " + tone;
  };
  let version = 0;
  const follow = async () => {
    const current = ++version;
    let failures = 0;
    const deadline = Date.now() + 3 * 3600 * 1000;
    for (let round = 0; Date.now() < deadline; round++) {
      if (round) await new Promise((resolve) => setTimeout(resolve, round < 20 ? 4000 : 15000));
      if (current !== version || !card.isConnected) return;
      if (document.hidden) continue;
      try {
        const response = await fetch("/accounts/binding-status?account_ref=" + encodeURIComponent(ref), {
          cache: "no-store", credentials: "same-origin", signal: AbortSignal.timeout(12000),
        });
        if (current !== version) return;
        if (response.status >= 500) throw new Error();
        const row = response.ok && !response.redirected && (await response.json()).accounts?.[0];
        if (current !== version) return;
        if (!row || row.account_ref !== ref || row.login_generation !== generation) {
          show("状态已变化", "warning");
          button.hidden = get("relogin-link").hidden = true;
          note("登录或权限已变化，请刷新账号页后核对。");
          return;
        }
        const status = row.session;
        show(status.label, status.tone);
        badge.hidden = !get("account-enabled").hidden;
        get("target-alert").hidden = !status.target_issue;
        get("session-time").textContent = status.when ? status.when + "（" + status.source + "）" : "暂无记录";
        get("cache-count").textContent = row.friend_count;
        get("relogin-link").hidden = !status.relogin;
        button.hidden = !status.retry;
        button.disabled = false;
        note(status.hint || (row.refreshing ? "登录已验证，正在刷新好友列表。" : ""));
        if (row.verification.state !== "verifying" && !row.refreshing) return;
        failures = 0;
      } catch {
        if (current !== version) return;
        if (++failures >= 3) break;
      }
    }
    note("暂时无法获取最新结果，请稍后刷新账号页核对。无需重复登录。");
  };
  button.addEventListener("click", async () => {
    button.disabled = true;
    try {
      const response = await fetch(button.dataset.retryLogin, {
        method: "POST", credentials: "same-origin", signal: AbortSignal.timeout(15000),
        body: new URLSearchParams({csrf_token: button.dataset.csrfToken, account_ref: ref, login_generation: generation}),
      });
      if (response.status !== 202) throw new Error();
      show("登录态验证中", "info");
      note("已提交验证，无需重复登录。");
      button.hidden = true;
    } catch {
      note("未能确认请求结果，正在核对最新状态。");
    }
    follow();
  });
  card.addEventListener("friend-bindings", follow);
  if (card.dataset.verifying === "1") follow();
});

// "Immediate patrol" on the accounts page: start it, then poll until it ends
// and reload so the server-rendered result is shown.
(() => {
  const buttons = document.querySelectorAll("[data-patrol-url]");
  buttons.forEach((button) => {
    const panel = button.closest("[data-patrol-panel]");
    const message = panel ? panel.querySelector("[data-patrol-message]") : null;
    const show = (text, level) => {
      if (!message) return;
      message.hidden = false;
      message.className = `notice-inline${level ? ` ${level}` : ""}`;
      message.textContent = text;
    };
    const poll = async () => {
      for (let round = 0; round < 120; round += 1) {
        await new Promise((resolve) => setTimeout(resolve, 3000));
        try {
          const response = await fetch(button.dataset.patrolStatusUrl, { credentials: "same-origin" });
          const data = await response.json().catch(() => ({}));
          if (data.state && data.state !== "running") {
            show(data.state === "done" ? `巡查完成：${data.conclusionLabel || ""}` : `巡查失败：${data.reason || ""}`, data.state === "done" ? "" : "warning");
            setTimeout(() => window.location.reload(), 800);
            return;
          }
        } catch (error) {
          // keep polling; a transient error is not the patrol's result
        }
      }
      show("巡查仍在进行，请稍后刷新页面查看结果。", "warning");
      button.disabled = false;
    };
    button.addEventListener("click", async () => {
      button.disabled = true;
      show("正在巡查：检查登录态并读取好友列表，不会打开聊天或发送消息…", "");
      try {
        const body = new FormData();
        body.set("csrf_token", button.dataset.csrfToken || "");
        const response = await fetch(button.dataset.patrolUrl, {
          method: "POST",
          body,
          credentials: "same-origin",
        });
        const data = await response.json().catch(() => ({}));
        if (response.status !== 202) {
          show(data.error || `无法开始巡查（${response.status}）`, "warning");
          button.disabled = false;
          return;
        }
        poll();
      } catch (error) {
        show(`无法开始巡查：${error.message}`, "warning");
        button.disabled = false;
      }
    });
  });
})();

// A click or tap on content that cannot take focus drops focus from a field. Chrome and
// Firefox already do this; Safari and touch browsers keep the field focused, so its focus
// ring would otherwise stay on screen until the next reload.
(() => {
  const focusable = "input, textarea, select, button, a[href], summary, label, [tabindex], [contenteditable]";
  document.addEventListener("pointerdown", (event) => {
    const active = document.activeElement;
    if (!active || !active.matches("input:not([type=checkbox]):not([type=radio]), textarea, select")) return;
    if (event.target instanceof Element && event.target.closest(focusable)) return;
    active.blur();
  }, true);
})();

// Focus rings belong to keyboard users. Record the last input in data-focus-mode so the
// stylesheet can drop :focus-visible rings after a pointer or touch interaction; iOS
// Safari otherwise paints a ring on script-focused elements that never goes away.
(() => {
  const root = document.documentElement;
  const set = (mode) => { if (root.dataset.focusMode !== mode) root.dataset.focusMode = mode; };
  document.addEventListener("keydown", (event) => {
    if (!["Shift", "Control", "Alt", "Meta"].includes(event.key)) set("keyboard");
  }, true);
  document.addEventListener("pointerdown", () => set("pointer"), true);
  set("pointer");
})();
