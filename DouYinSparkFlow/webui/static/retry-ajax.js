(function () {
  var inflight = false;
  var toastTimer = null;

  function showToast(text, level) {
    var el = document.getElementById('v3-ajax-toast');
    if (!el) {
      el = document.createElement('div');
      el.id = 'v3-ajax-toast';
      el.className = 'v3-toast';
      el.setAttribute('role', 'status');
      el.setAttribute('aria-live', 'polite');
      document.body.appendChild(el);
    }
    el.textContent = text || '';
    el.className = 'v3-toast level-' + (level || 'info') + ' show';
    window.clearTimeout(toastTimer);
    toastTimer = window.setTimeout(function () { el.classList.remove('show'); }, 4500);
  }

  function relatedForms(form) {
    var acc = (form.querySelector('input[name="account_ref"]') || {}).value || '';
    var target = (form.querySelector('input[name="target"]') || {}).value || '';
    return Array.prototype.filter.call(document.querySelectorAll('form[data-retry-ajax]'), function (f) {
      var a = (f.querySelector('input[name="account_ref"]') || {}).value || '';
      var t = (f.querySelector('input[name="target"]') || {}).value || '';
      return a === acc && t === target;
    });
  }

  function relatedContainers(forms) {
    var list = [];
    forms.forEach(function (f) {
      var row = f.closest('.v3-target-row');
      if (row && list.indexOf(row) === -1) list.push(row);
      var panel = f.closest('[data-detail-panel], [data-mobile-panel]');
      if (panel && list.indexOf(panel) === -1) list.push(panel);
    });
    return list;
  }

  function updateKvRows(container, sendLabel, sendCls, detailText) {
    container.querySelectorAll('.v3-kv-row').forEach(function (kv) {
      var labelEl = kv.querySelector(':scope > span:first-child');
      if (!labelEl) return;
      var key = labelEl.textContent.trim();
      if (key === '发送状态' && sendLabel) {
        var b = kv.querySelector('b');
        if (b) { b.textContent = sendLabel; b.className = 'v3-send-state ' + (sendCls || 'neutral'); }
      } else if (key === '原因 / 说明' && detailText) {
        var val = kv.querySelector('.v3-kv-val');
        if (val) val.textContent = detailText;
      } else if (key === '今日记录') {
        var r = kv.querySelector('span:last-child');
        if (r) r.textContent = '刚刚手动发送';
      }
    });
  }

  function paintSvgLit(scope, lit) {
    var svgs = scope.querySelectorAll('svg');
    svgs.forEach(function (svg) {
      var paths = svg.querySelectorAll('path');
      if (paths[0]) paths[0].setAttribute('fill', lit ? '#FF6A1A' : 'var(--v3-flame-dim)');
      if (paths[1]) paths[1].setAttribute('fill', lit ? '#FFD34D' : 'var(--v3-flame-dim-in)');
    });
  }

  function applyFlameResult(containers, f, onlySentMessage) {
    if (!f) return;
    var state = f.flameState === null || f.flameState === undefined ? null : Number(f.flameState);
    var lit = state === 1;
    var daysText = (f.flameDays !== null && f.flameDays !== undefined) ? String(f.flameDays) : '—';
    var pillText = state === 1 ? '火花已亮' : (state === 2 ? '等对方回' : (state === 3 ? '恢复窗口' : (f.stale ? '待同步今日状态' : '未同步火苗')));
    var kvText = (f.flameDays !== null && f.flameDays !== undefined ? daysText + ' 天 · ' : '') + (f.flameSub || '');
    containers.forEach(function (c) {
      if (!onlySentMessage) {
        var cells = c.classList.contains('v3-target-row') ? [c.querySelector('.v3-flame-cell')] : [];
        if (c.querySelectorAll('.v3-d-flame').length) cells = cells.concat(Array.prototype.slice.call(c.querySelectorAll('.v3-d-flame')));
        cells.forEach(function (cell) {
          if (!cell) return;
          cell.classList.toggle('lit', lit);
          cell.classList.toggle('recover', state === 3);
          if (cell.classList.contains('v3-flame-cell')) {
            cell.title = state === 1 ? '火花已亮' : (state === 2 ? '火花待互动' : (state === 3 ? '断火恢复窗口' : '今日火苗状态待同步'));
            var b = cell.querySelector('.v3-flame-days b');
            if (b) b.textContent = daysText;
          }
          paintSvgLit(cell, lit);
        });
        if (c.classList.contains('v3-target-row')) {
          var small = c.querySelector('.v3-row-copy small');
          if (small && f.flameSub) small.textContent = f.flameSub;
        }
        c.querySelectorAll('.v3-d-pill').forEach(function (pill) {
          pill.textContent = pillText;
          pill.className = 'v3-d-pill' + (state === 1 ? ' ok' : (state === 3 ? ' warn' : ''));
        });
      }
      c.querySelectorAll('.v3-kv-row').forEach(function (kv) {
        var labelEl = kv.querySelector(':scope > span:first-child');
        if (!labelEl) return;
        var lbl = labelEl.textContent.trim();
        if (lbl === '今日发送内容' && f.sentMessage !== undefined) {
          var mv = kv.querySelector('.v3-kv-val');
          if (mv) {
            mv.textContent = f.sentMessage || '—';
            mv.className = 'v3-kv-val v3-sent-msg' + (f.sentMessage ? '' : ' is-empty');
          }
        } else if (!onlySentMessage && lbl === '火花状态' && kvText) {
          var b = kv.querySelector('b');
          if (b) b.textContent = kvText;
        }
      });
    });
  }

  function applyFlameMap(rowsMap, onlyItemKey, onlySentMessage) {
    if (!rowsMap || typeof rowsMap !== 'object') return;
    Object.keys(rowsMap).forEach(function (key) {
      if (onlyItemKey && key !== onlyItemKey) return;
      var f = rowsMap[key];
      var containers = [];
      document.querySelectorAll('.v3-target-row').forEach(function (r) {
        if (r.getAttribute('data-item-id') === key) containers.push(r);
      });
      document.querySelectorAll('[data-detail-panel], [data-mobile-panel]').forEach(function (p) {
        if (p.getAttribute('data-detail-panel') === key || p.getAttribute('data-mobile-panel') === key) containers.push(p);
      });
      if (containers.length) applyFlameResult(containers, f, onlySentMessage);
    });
  }

  window.sparkflowApplyFlameMap = applyFlameMap;

  function syncFlameAfterSend(form, containers) {
    var acc = (form.querySelector('input[name="account_ref"]') || {}).value || '';
    var target = (form.querySelector('input[name="target"]') || {}).value || '';
    if (!acc || !target) return;
    var row = containers.filter(function (c) { return c.classList.contains('v3-target-row'); })[0];
    var itemKey = row ? (row.getAttribute('data-item-id') || '') : '';
    var started = Date.now();
    var sawRunning = false;
    function pullRows(onlySent) {
      return fetch('/api/flame-rows', { credentials: 'same-origin', cache: 'no-store' })
        .then(function (r) { return r.ok ? r.json() : null; })
        .then(function (res) {
          if (res && res.ok && res.rows) applyFlameMap(res.rows, itemKey || null, onlySent);
        })
        .catch(function () {});
    }
    pullRows(true);
    var timer = window.setInterval(function () {
      fetch('/api/flame-sync-status', { credentials: 'same-origin', cache: 'no-store' })
        .then(function (r) { return r.ok ? r.json() : null; })
        .then(function (data) {
          if (data && data.running) sawRunning = true;
          var finished = data && data.running === false && (sawRunning || Date.now() - started > 4500);
          if (finished || Date.now() - started > 150000) {
            window.clearInterval(timer);
            pullRows(false);
          }
        })
        .catch(function () {});
    }, 3000);
  }

  function finishSend(containers, data, networkError) {
    var hasState = !!data.sendLabel;
    containers.forEach(function (c) {
      if (c.classList.contains('v3-target-row')) {
        c.classList.remove('v3-row-sending');
        var st = c.querySelector('.v3-send-state');
        if (st && hasState && !networkError) {
          st.textContent = data.sendLabel;
          st.className = 'v3-send-state ' + (data.sendCls || 'neutral');
        } else if (st && c.dataset.prevLabel) {
          st.textContent = c.dataset.prevLabel;
          st.className = c.dataset.prevCls || 'v3-send-state neutral';
        }
        var small = c.querySelector('.v3-row-copy small');
        if (small) {
          small.textContent = (!networkError && data.sub) ? data.sub : (c.dataset.prevSub || small.textContent);
        }
      }
      if (hasState && !networkError) {
        updateKvRows(c, data.sendLabel, data.sendCls, data.message);
      }
      c.querySelectorAll('button[type="submit"]').forEach(function (b) {
        b.classList.remove('sending');
        b.textContent = (!networkError && data.buttonText) ? data.buttonText : '发送';
        b.disabled = (!networkError && data.canRetry === false);
      });
    });
    // Buttons directly inside forms (all are covered by containers, this is a safety net)
    containers.forEach(function (c) {
      if (c.tagName === 'FORM') c.querySelectorAll('button').forEach(function (b) { b.classList.remove('sending'); });
    });
  }

  async function runSend(form) {
    if (inflight) {
      showToast('正在发送上一条目标，请等它完成后再试。', 'warning');
      return;
    }
    inflight = true;
    var forms = relatedForms(form);
    if (forms.indexOf(form) === -1) forms.push(form);
    var containers = relatedContainers(forms);
    // Ensure every related form button is disabled and labeled
    var allBtns = [];
    forms.forEach(function (f) {
      f.querySelectorAll('button[type="submit"]').forEach(function (b) { if (allBtns.indexOf(b) === -1) allBtns.push(b); });
    });
    containers.forEach(function (c) {
      if (c.classList.contains('v3-target-row')) {
        if (!c.dataset.prevSub) c.dataset.prevSub = (c.querySelector('.v3-row-copy small') || {}).textContent || '';
        var st = c.querySelector('.v3-send-state');
        if (st) {
          c.dataset.prevLabel = st.textContent;
          c.dataset.prevCls = st.className;
          st.textContent = '正在发送';
          st.className = 'v3-send-state warn';
        }
        c.classList.add('v3-row-sending');
      }
    });
    allBtns.forEach(function (b) {
      b.disabled = true; b.classList.add('sending'); b.textContent = '正在发送';
    });

    var controller = new AbortController();
    var timeout = window.setTimeout(function () { controller.abort(); }, 180000);
    try {
      var resp = await fetch(form.action, {
        method: 'POST',
        body: new FormData(form),
        credentials: 'same-origin',
        headers: { 'X-Requested-With': 'XMLHttpRequest' },
        signal: controller.signal,
      });
      var data = {};
      try { data = await resp.json(); } catch (e) {}
      if (!resp.ok && !data.message) data.message = '发送请求失败（HTTP ' + resp.status + '），请稍后重试。';
      finishSend(containers, data, false);
      if (data && data.flameSync) {
        syncFlameAfterSend(form, containers);
      }
      showToast(data.message || '操作已完成。', data.level || (data.ok ? 'success' : 'warning'));
    } catch (err) {
      var msg = (err && err.name === 'AbortError')
        ? '发送等待超时，请先刷新页面或核对聊天记录确认是否已送达。'
        : '网络连接中断，本次结果未知，请先核对聊天记录。';
      finishSend(containers, { message: msg }, true);
      showToast(msg, 'error');
    } finally {
      window.clearTimeout(timeout);
      inflight = false;
    }
  }

  window.addEventListener('sparkflow:form-confirmed', function (ev) {
    var form = ev.detail && ev.detail.form;
    if (!form || form.getAttribute('data-retry-ajax') !== '1') return;
    ev.preventDefault();
    runSend(form);
  });

  document.addEventListener('submit', function (ev) {
    var form = ev.target;
    if (!form || form.getAttribute('data-retry-ajax') !== '1') return;
    if (ev.defaultPrevented) return;
    if (form.hasAttribute('data-confirm')) return; // handled by confirm dialog
    ev.preventDefault();
    runSend(form);
  });
})();
