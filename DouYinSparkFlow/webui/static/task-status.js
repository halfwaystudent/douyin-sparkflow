(function () {
  var card = null;
  var titleEl = null;
  var subEl = null;
  var pollTimer = null;
  var hideTimer = null;
  var wasRunning = false;
  var manualClickUntil = 0;
  var lastShownId = '';
  try { lastShownId = sessionStorage.getItem('sf-task-last-shown') || ''; } catch (e) {}

  function initDom() {
    if (card) return true;
    card = document.getElementById('sf-task-card');
    if (!card) return false;
    titleEl = card.querySelector('[data-task-title]');
    subEl = card.querySelector('[data-task-sub]');
    var closeBtn = card.querySelector('[data-task-close]');
    if (closeBtn) closeBtn.addEventListener('click', function () {
      window.clearTimeout(hideTimer);
      card.hidden = true;
    });
    return true;
  }

  function heroForm() {
    return document.querySelector('form[action="/ops/run-unsent"]');
  }

  function updateHero(data) {
    var form = heroForm();
    if (!form) return;
    var btn = form.querySelector('button[type="submit"]');
    var note = document.getElementById('v3-bulk-note');
    if (data.running) {
      if (btn) { btn.disabled = true; btn.textContent = '后台发送中…'; }
      if (note) note.textContent = '后台正在发送，完成后会自动提示';
    } else {
      var n = typeof data.runnableUnsent === 'number' ? data.runnableUnsent : null;
      if (btn) {
        btn.disabled = (n === 0);
        btn.textContent = n && n > 0 ? ('发送待发送（' + n + '）') : '发送待发送';
      }
      if (note) note.textContent = (n === 0) ? '暂无可自动发送目标 · 可手动单发' : '';
    }
  }

  function showCard(cls, title, sub, autoHideMs) {
    if (!initDom()) return;
    window.clearTimeout(hideTimer);
    card.hidden = false;
    card.className = 'v3-task-card ' + cls;
    if (titleEl) titleEl.textContent = title;
    if (subEl) subEl.textContent = sub || '';
    if (autoHideMs && autoHideMs > 0) {
      hideTimer = window.setTimeout(function () { card.hidden = true; }, autoHideMs);
    }
  }

  function applyHeroProgress(summary) {
    if (!summary) return;
    if (summary.todayConfirmed != null && summary.todayTotal != null) {
      var score = document.querySelector('[data-score]');
      if (score) score.textContent = summary.todayConfirmed + ' / ' + summary.todayTotal;
      var bar = document.querySelector('.v3-progress');
      if (bar && summary.todayTotal > 0) {
        bar.setAttribute('aria-valuenow', String(summary.todayConfirmed));
        var fill = bar.querySelector('div');
        if (fill) fill.style.width = Math.min(100, Math.round(summary.todayConfirmed * 1000 / summary.todayTotal) / 10) + '%';
      }
    }
  }

  function applyStatus(data) {
    updateHero(data);
    if (data.running) {
      wasRunning = true;
      var label = data.label || '发送任务';
      showCard('is-running', '后台正在发送', label + '进行中 · 已运行约 ' + (data.ageSeconds || 0) + ' 秒，完成后会自动提示。', 0);
      return;
    }

    var nowSec = Date.now() / 1000;
    var freshFinish = data.finishedAt && (nowSec - data.finishedAt < 90) && data.stateId && data.stateId !== lastShownId;
    if (wasRunning || freshFinish) {
      wasRunning = false;
      if (data.stateId) {
        lastShownId = data.stateId;
        try { sessionStorage.setItem('sf-task-last-shown', lastShownId); } catch (e) {}
      }
      var summary = data.summary;
      if (summary && summary.skipped) {
        showCard('is-warn', '任务已结束 · 本次未发送', summary.text || '本次没有执行发送。', 18000);
      } else if (summary) {
        showCard('is-done', '发送完成', summary.text || '后台发送已完成。', 18000);
      } else {
        showCard('is-done', '发送完成', '后台发送任务已结束，最新结果已更新。', 18000);
      }
      applyHeroProgress(summary);
    }
  }

  function scheduleNext(ms) {
    window.clearTimeout(pollTimer);
    pollTimer = window.setTimeout(poll, ms);
  }

  function poll() {
    if (document.visibilityState === 'hidden') {
      scheduleNext(4000);
      return;
    }
    fetch('/api/task-status', { credentials: 'same-origin', cache: 'no-store', headers: { 'Accept': 'application/json' } })
      .then(function (r) { return r.ok ? r.json() : null; })
      .then(function (data) {
        if (data) applyStatus(data);
        var fast = data && data.running || Date.now() < manualClickUntil;
        scheduleNext(fast ? 2000 : 5000);
      })
      .catch(function () { scheduleNext(5000); });
  }

  function submitManual(form) {
    var btn = form.querySelector('button[type="submit"]');
    if (btn) { btn.disabled = true; btn.textContent = '正在启动…'; }
    manualClickUntil = Date.now() + 20000;
    fetch(form.action, {
      method: 'POST',
      body: new FormData(form),
      credentials: 'same-origin',
      headers: { 'X-Requested-With': 'XMLHttpRequest' },
    })
      .then(function (r) { return r.json().catch(function () { return { ok: false, message: '启动请求失败（HTTP ' + r.status + '）。' }; }); })
      .then(function (data) {
        if (data && (data.started || (data.ok && data.running))) {
          wasRunning = true;
          showCard('is-running', '后台正在发送', '手动补发任务已启动，正在准备执行环境…', 0);
          updateHero({ running: true });
          window.setTimeout(poll, 400);
        } else {
          var msg = (data && data.message) || '本次补发未启动。';
          showCard('is-warn', data && data.running ? '已有任务在运行' : '未启动发送', msg, 15000);
          wasRunning = !!(data && data.running);
          poll();
        }
      })
      .catch(function () {
        showCard('is-warn', '启动请求失败', '网络异常，未能启动补发任务，请检查连接后重试。', 12000);
        poll();
      });
  }

  window.addEventListener('sparkflow:form-confirmed', function (ev) {
    var form = ev.detail && ev.detail.form;
    if (!form || form.getAttribute('data-manual-run') !== '1') return;
    ev.preventDefault();
    submitManual(form);
  });

  document.addEventListener('submit', function (ev) {
    var form = ev.target;
    if (!form || form.getAttribute('data-manual-run') !== '1') return;
    if (ev.defaultPrevented || form.hasAttribute('data-confirm')) return;
    ev.preventDefault();
    submitManual(form);
  });

  document.addEventListener('visibilitychange', function () {
    if (document.visibilityState === 'visible') scheduleNext(100);
  });

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', function () { initDom(); scheduleNext(300); });
  } else {
    initDom();
    scheduleNext(300);
  }
})();
