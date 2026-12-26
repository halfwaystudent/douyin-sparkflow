(() => {
  const start = () => {
    const panel = document.querySelector("[data-login-interaction]");
    const root = document.getElementById("login-desktop-controls");
    if (!panel || !root) return;
    const image = panel.querySelector("[data-interaction-image]");
    const status = panel.querySelector("[data-interaction-status]");
    const input = panel.querySelector("[data-interaction-keyboard]");
    const refresh = panel.querySelector("[data-interaction-refresh]");
    const zoom = panel.querySelector("[data-browser-zoom]");
    const pan = panel.querySelector("[data-browser-pan]");
    const viewport = panel.querySelector(".interaction-viewport");
    let panStart = null;
    const setPan = (enabled) => {
      panStart = null;
      panel.classList.toggle("panning", enabled);
      if (!pan) return;
      pan.setAttribute("aria-pressed", String(enabled));
      pan.textContent = enabled ? "操作窗口" : "移动画面";
      if (enabled) message("拖动画面定位，点“操作窗口”后就能继续点击和输入。");
      else if (ready) message("点击画面里的输入框即可打字。");
    };
    const setZoom = (enabled) => {
      if (!zoom || !viewport || !pan) return;
      panel.classList.toggle("zoomed", enabled);
      zoom.setAttribute("aria-pressed", String(enabled));
      zoom.textContent = enabled ? "适应屏幕" : "放大画面";
      pan.hidden = !enabled;
      setPan(false);
      // The creator login form sits on the right, around (0.78, 0.43).
      viewport.scrollLeft = enabled ? viewport.scrollWidth * 0.78 - viewport.clientWidth / 2 : 0;
      viewport.scrollTop = enabled ? viewport.scrollHeight * 0.43 - viewport.clientHeight / 2 : 0;
    };
    zoom?.addEventListener("click", () => setZoom(!panel.classList.contains("zoomed")));
    pan?.addEventListener("click", () => setPan(!panel.classList.contains("panning")));
    let stopped = false, frameBusy = false, objectUrl = "", dragging = false;
    let timer = null, epoch = 0, ready = false, failures = 0, statusUntil = 0;
    let lastPoint = null, pendingMove = null, moving = false, queue = Promise.resolve(), pendingActions = 0;
    let wheelTimer = null, wheelSending = false, pendingWheel = 0, lastActivity = Date.now();
    const requests = new Set();
    const ticket = () => root.dataset.workspaceActive === "1" ? root.dataset.workspaceTicket || "" : "";
    const visible = () => !stopped && panel.open && document.visibilityState === "visible";
    const eligible = () => visible() && Boolean(ticket());
    const current = (heldTicket, heldEpoch) => eligible() && heldTicket === ticket() && heldEpoch === epoch;
    const message = (text, hold = 0) => { status.textContent = text; statusUntil = hold ? Date.now() + hold : 0; };
    const setReady = (value) => {
      ready = value;
      if (zoom) zoom.disabled = !value;
      input.disabled = !value;
      if (!value) { input.blur(); forgetFocus(); }
    };
    const clear = () => {
      input.value = "";
      setZoom(false);
      image.hidden = true;
      image.removeAttribute("src");
      if (objectUrl) URL.revokeObjectURL(objectUrl);
      objectUrl = "";
      dragging = false;
      moving = false;
      pendingMove = null;
      pendingWheel = 0;
      wheelSending = false;
      setReady(false);
    };
    const pause = () => {
      epoch += 1;
      clearTimeout(timer);
      clearTimeout(wheelTimer);
      timer = wheelTimer = null;
      pendingActions = 0;
      queue = Promise.resolve();
      requests.forEach((request) => request.abort());
      clear();
      panel.removeAttribute("aria-busy");
    };
    const request = async (operation, value, heldTicket, heldEpoch) => {
      if (!current(heldTicket, heldEpoch)) return null;
      const controller = new AbortController();
      const timeout = setTimeout(() => controller.abort(), 10000);
      requests.add(controller);
      const form = new FormData();
      form.set("csrf_token", root.dataset.csrfToken || "");
      form.set("ticket", heldTicket);
      if (value) form.set("action", JSON.stringify(value));
      try {
        const response = await fetch(`/login-desktop/interaction/${operation}`, {
          method: "POST", body: form, credentials: "same-origin", cache: "no-store", signal: controller.signal,
        });
        if (!current(heldTicket, heldEpoch)) return null;
        if (!response.ok) {
          const data = await response.json().catch(() => ({}));
          if (!current(heldTicket, heldEpoch)) return null;
          if (response.status === 423) {
            pause();
            root.dataset.workspaceActive = "0";
            message("工作区已释放，请重新检查工作区后继续。");
            root.dispatchEvent(new Event("login-interaction-lease-lost"));
            return null;
          }
          throw new Error(data.error || "登录窗口暂时不可用");
        }
        const result = operation === "screen" ? await response.blob() : await response.json();
        return current(heldTicket, heldEpoch) ? result : null;
      } finally {
        clearTimeout(timeout);
        requests.delete(controller);
      }
    };
    const schedule = (delay = 0) => {
      clearTimeout(timer);
      timer = eligible() ? setTimeout(frame, delay) : null;
    };
    const action = (value) => {
      const heldTicket = ticket(), heldEpoch = epoch;
      if (!eligible() || !ready) {
        message("请先等待当前登录窗口显示，再点击窗口中的输入框。");
        return Promise.resolve(false);
      }
      lastActivity = Date.now();
      pendingActions += 1;
      clearTimeout(timer);
      const focus = activeFocus;
      const task = queue.catch(() => {}).then(async () => {
        if (!current(heldTicket, heldEpoch)) return false;
        if ((value.type === "text" || value.type === "key") && !focus?.editable) return false;
        const result = await request("action", value, heldTicket, heldEpoch);
        if (value.phase === "up" && focus) {
          focus.editable = result?.editable === true;
          if (!focus.editable && activeFocus === focus) input.blur();
        }
        return Boolean(result);
      }).finally(() => {
        if (heldEpoch === epoch) {
          pendingActions -= 1;
          if (!pendingActions && !dragging) schedule(150);
        }
      });
      task.catch((error) => {
        if (current(heldTicket, heldEpoch)) message(error.name === "AbortError"
          ? "未收到操作结果，请先核对窗口变化，不要重复输入。"
          : error.message, 8000);
      });
      queue = task;
      return task;
    };
    // Chromium can return a valid JPEG before the login page has painted.
    const isBlankFrame = (source) => {
      const sample = document.createElement("canvas");
      sample.width = 160;
      sample.height = 100;
      const ctx = sample.getContext("2d");
      if (!ctx) return false;
      ctx.drawImage(source, 0, 0, sample.width, sample.height);
      const pixels = ctx.getImageData(0, 0, sample.width, sample.height).data;
      let marks = 0;
      for (let i = 0; i < pixels.length; i += 4) {
        if (Math.min(pixels[i], pixels[i + 1], pixels[i + 2]) < 220 && ++marks >= 32) return false;
      }
      return true;
    };
    const frame = async () => {
      timer = null;
      if (!eligible() || frameBusy) return;
      if (pendingActions || dragging) { schedule(250); return; }
      const heldTicket = ticket(), heldEpoch = epoch;
      frameBusy = true;
      panel.setAttribute("aria-busy", "true");
      if (!ready && Date.now() >= statusUntil) message("正在读取登录窗口…网络较慢时需要几秒，请稍候。");
      try {
        const blob = await request("screen", null, heldTicket, heldEpoch);
        if (!blob || !current(heldTicket, heldEpoch)) return;
        const next = URL.createObjectURL(blob);
        const firstFrame = !objectUrl;
        const previous = objectUrl;
        try {
          const candidate = new Image();
          candidate.src = next;
          await candidate.decode();
          if (!current(heldTicket, heldEpoch)) return;
          if (isBlankFrame(candidate)) {
            setReady(false);
            image.hidden = true;
            message("抖音登录页仍在加载，正在自动更新画面。", 2500);
            return;
          }
          image.src = next;
          objectUrl = next;
        } finally {
          if (objectUrl !== next) URL.revokeObjectURL(next);
        }
        image.hidden = false;
        if (firstFrame && document.body.classList.contains("login-browser") && window.matchMedia("(max-width: 700px)").matches) {
          setZoom(true);
        }
        if (previous) URL.revokeObjectURL(previous);
        failures = 0;
        setReady(true);
        if (Date.now() >= statusUntil && !panel.classList.contains("panning")) message("直接点击画面里的输入框打字，需要拖动验证时可直接拖动。");
      } catch (error) {
        if (current(heldTicket, heldEpoch)) {
          failures += 1;
          setReady(false);
          message(error.name === "AbortError" ? "画面读取超时，正在重试。也可以点“更新画面”。" : `${error.message}，正在重试。`, 3000);
        }
      } finally {
        frameBusy = false;
        if (heldEpoch === epoch) panel.removeAttribute("aria-busy");
        if (eligible()) schedule(heldEpoch !== epoch ? 0 : failures
          ? Math.min(10000, 1500 * 2 ** (failures - 1))
          : !ready ? 800 : Date.now() - lastActivity < 10000 ? 1200 : 3000);
      }
    };
    const point = (event) => {
      const rect = image.getBoundingClientRect();
      return {
        x: Math.max(0, Math.min(image.naturalWidth - 1, (event.clientX - rect.left) * image.naturalWidth / rect.width)),
        y: Math.max(0, Math.min(image.naturalHeight - 1, (event.clientY - rect.top) * image.naturalHeight / rect.height)),
      };
    };
    const move = async () => {
      if (moving) return;
      moving = true;
      const heldEpoch = epoch;
      try {
        while (heldEpoch === epoch && pendingMove && dragging) {
          const next = pendingMove;
          pendingMove = null;
          await action({type: "pointer", phase: "move", ...next});
        }
      } catch { /* The request handler displays the error. */ }
      finally { if (heldEpoch === epoch) moving = false; }
    };
    image.addEventListener("pointerdown", (event) => {
      if (!eligible() || !ready || !event.isPrimary || event.button !== 0) return;
      event.preventDefault();
      image.setPointerCapture(event.pointerId);
      if (panel.classList.contains("panning")) {
        panStart = { x: event.clientX + viewport.scrollLeft, y: event.clientY + viewport.scrollTop };
        return;
      }
      forgetFocus();
      activeFocus = { editable: false };
      dragging = true;
      lastPoint = point(event);
      action({type: "pointer", phase: "down", ...lastPoint});
    });
    image.addEventListener("pointermove", (event) => {
      if (!event.isPrimary) return;
      if (panStart) {
        viewport.scrollLeft = panStart.x - event.clientX;
        viewport.scrollTop = panStart.y - event.clientY;
        return;
      }
      if (!dragging) return;
      lastPoint = point(event);
      pendingMove = lastPoint;
      move();
    });
    const release = (event) => {
      if (!event.isPrimary) return;
      panStart = null;
      if (!dragging) return;
      lastPoint = point(event);
      dragging = false;
      pendingMove = null;
      // Focus synchronously within the touch gesture for mobile keyboards.
      if (event.type === "pointerup" && document.body.classList.contains("login-browser")) {
        input.focus({ preventScroll: true });
      }
      action({type: "pointer", phase: "up", ...lastPoint});
    };
    image.addEventListener("pointerup", release);
    image.addEventListener("pointercancel", release);
    image.addEventListener("contextmenu", (event) => event.preventDefault());
    image.addEventListener("dragstart", (event) => event.preventDefault());
    const flushWheel = () => {
      wheelTimer = null;
      if (wheelSending || !pendingWheel || !eligible() || !ready) return;
      const dy = pendingWheel, heldEpoch = epoch;
      pendingWheel = 0;
      wheelSending = true;
      action({type: "wheel", dy}).catch(() => {}).finally(() => {
        if (heldEpoch !== epoch) return;
        wheelSending = false;
        if (pendingWheel) wheelTimer = setTimeout(flushWheel, 80);
      });
    };
    image.addEventListener("wheel", (event) => {
      if (panel.classList.contains("panning")) return;
      if (!eligible() || !ready) return;
      event.preventDefault();
      pendingWheel = Math.max(-800, Math.min(800, pendingWheel + event.deltaY));
      if (!wheelTimer && !wheelSending) wheelTimer = setTimeout(flushWheel, 80);
    }, {passive: false});
    // Only the focused proxy for this page receives keystrokes. The remote
    // pointer result gates the queued edits, including fast typing on touch.
    // Keep an edit attached to the click that preceded it. A fast tap on
    // the next field must not discard characters already in the queue.
    let activeFocus = null, composing = false;
    const forgetFocus = () => {
      activeFocus = null;
      composing = false;
      input.value = "";
    };
    input.addEventListener("blur", forgetFocus);
    window.addEventListener("blur", () => input.blur());
    const typing = () => activeFocus && eligible() && ready && document.activeElement === input;
    window.visualViewport?.addEventListener("resize", () => {
      if (!typing() || !lastPoint || !image.naturalHeight) return;
      const rect = image.getBoundingClientRect();
      const y = rect.top + lastPoint.y * rect.height / image.naturalHeight;
      const visible = window.visualViewport;
      if (y > visible.offsetTop + visible.height - 44) window.scrollBy(0, y - visible.offsetTop - visible.height / 2);
    });
    const sendText = () => {
      if (composing) return;
      const text = input.value;
      input.value = "";
      if (!typing() || !text) return;
      action({type: "text", text});
    };
    input.addEventListener("compositionstart", () => { composing = true; });
    input.addEventListener("compositionend", () => { composing = false; sendText(); });
    input.addEventListener("input", (event) => { if (!event.isComposing) sendText(); });
    input.addEventListener("beforeinput", (event) => {
      if (composing || event.isComposing || !typing()) return;
      const key = {deleteContentBackward: "Backspace", deleteContentForward: "Delete", insertLineBreak: "Enter"}[event.inputType];
      if (key) { event.preventDefault(); action({type: "key", key}); }
    });
    input.addEventListener("keydown", (event) => {
      if (composing || event.isComposing || !typing()) return;
      const key = (event.ctrlKey || event.metaKey) && event.key.toLowerCase() === "a" ? "Control+A" : event.key;
      if (!["Backspace", "Delete", "Enter", "Escape", "Control+A", "ArrowLeft", "ArrowRight", "Home", "End"].includes(key)) return;
      event.preventDefault();
      if (key !== "Enter" || !event.repeat) action({type: "key", key});
    });
    refresh?.addEventListener("click", () => { failures = 0; statusUntil = 0; schedule(); });
    const wake = () => {
      if (!visible()) return;
      if (!ticket()) {
        setReady(false);
        message("正在等待登录工作区，分配后会自动显示画面。");
        return;
      }
      failures = 0;
      statusUntil = 0;
      lastActivity = Date.now();
      schedule();
    };
    panel.addEventListener("toggle", () => {
      if (panel.open) wake();
      else pause();
    });
    let lastTicket = ticket();
    new MutationObserver(() => {
      const next = ticket();
      if (next !== lastTicket) {
        lastTicket = next;
        pause();
        wake();
      }
    }).observe(root, {attributes: true, attributeFilter: ["data-workspace-ticket", "data-workspace-active"]});
    document.addEventListener("visibilitychange", () => {
      pause();
      if (document.visibilityState === "visible") wake();
      else message("已暂停画面更新。回到本页后会先检查工作区，再显示最新窗口。");
    });
    window.addEventListener("pagehide", () => { stopped = true; pause(); });
    window.addEventListener("pageshow", (event) => {
      if (event.persisted) { stopped = false; pause(); wake(); }
    });
    setReady(false);
    wake();
  };
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", start, {once: true});
  else start();
})();
