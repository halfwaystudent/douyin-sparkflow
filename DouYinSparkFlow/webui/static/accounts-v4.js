(() => {
  const split = document.querySelector('[data-acct-split]');
  if (!split) return;
  const mobileMq = window.matchMedia('(max-width: 899px)');
  const rows = [...split.querySelectorAll('[data-acct-select]')];
  const panels = [...split.querySelectorAll('[data-acct-panel]')];
  if (!panels.length) return;

  const refFromLocation = () => {
    const hash = location.hash || '';
    if (hash.startsWith('#account-')) {
      try { return decodeURIComponent(hash.slice(9)); } catch { return hash.slice(9); }
    }
    const anchor = new URLSearchParams(location.search).get('_anchor') || '';
    if (anchor.startsWith('account-')) {
      try { return decodeURIComponent(anchor.slice(8)); } catch { return anchor.slice(8); }
    }
    return '';
  };

  const syncLeftSummary = () => {
    for (const row of rows) {
      const ref = row.dataset.acctSelect;
      const panel = panels.find((p) => p.dataset.acctPanel === ref);
      if (!panel) continue;
      const name = panel.querySelector('[data-account-saved-name]');
      const count = panel.querySelector('[data-account-target-count]');
      const badge = panel.querySelector('[data-session-status]');
      const enabledBadge = panel.querySelector('[data-account-enabled]');
      const leftName = row.querySelector('[data-acct-list-name]');
      const leftCount = row.querySelector('[data-acct-list-count]');
      const leftBadge = row.querySelector('[data-acct-list-badge]');
      if (name && leftName) leftName.textContent = name.textContent;
      if (count && leftCount) leftCount.textContent = count.textContent;
      if (badge && leftBadge && !badge.hidden) {
        leftBadge.textContent = badge.textContent;
        leftBadge.className = `pill ${badge.classList.contains('success') ? 'success' : badge.classList.contains('warning') ? 'warning' : badge.classList.contains('danger') ? 'danger' : 'info'}`;
        leftBadge.hidden = false;
      } else if (enabledBadge && leftBadge && !enabledBadge.hidden) {
        leftBadge.textContent = '已停用';
        leftBadge.className = 'pill';
        leftBadge.hidden = false;
      }
    }
  };

  const applySelection = (ref, { push = false, openMobileDetail = false } = {}) => {
    if (!panels.some((p) => p.dataset.acctPanel === ref)) {
      const legacy = panels.find((p) => p.dataset.legacyId === ref);
      ref = legacy ? legacy.dataset.acctPanel : panels[0].dataset.acctPanel;
    }
    for (const p of panels) {
      const active = p.dataset.acctPanel === ref;
      p.hidden = !active;
      if (!p.open) p.open = true;
    }
    for (const r of rows) {
      const active = r.dataset.acctSelect === ref;
      r.classList.toggle('selected', active);
      if (active) r.setAttribute('aria-current', 'true');
      else r.removeAttribute('aria-current');
    }
    if (mobileMq.matches && openMobileDetail) {
      split.classList.add('show-detail');
    } else if (!mobileMq.matches) {
      split.classList.remove('show-detail');
    }
    if (push) {
      const url = new URL(location.href);
      url.hash = `account-${encodeURIComponent(ref)}`;
      history.pushState(null, '', url.pathname + url.search + url.hash);
    }
    syncLeftSummary();
    if (window.lucide) window.lucide.createIcons({ attrs: { 'aria-hidden': 'true' } });
  };

  for (const row of rows) {
    row.addEventListener('click', (e) => {
      e.preventDefault();
      applySelection(row.dataset.acctSelect, { push: true, openMobileDetail: true });
    });
  }
  for (const panel of panels) {
    const summary = panel.querySelector(':scope > summary');
    if (summary) summary.addEventListener('click', (e) => e.preventDefault());
    const tabs = [...panel.querySelectorAll('[data-target-tab]')];
    const panes = [...panel.querySelectorAll('[data-target-pane]')];
    if (tabs.length) {
      const setTab = (key) => {
        tabs.forEach((t) => t.setAttribute('aria-selected', String(t.dataset.targetTab === key)));
        panes.forEach((p) => { p.hidden = p.dataset.targetPane !== key; });
        if (window.lucide) window.lucide.createIcons({ attrs: { 'aria-hidden': 'true' } });
      };
      tabs.forEach((t) => t.addEventListener('click', () => setTab(t.dataset.targetTab)));
      setTab(tabs.find((t) => t.getAttribute('aria-selected') === 'true')?.dataset.targetTab || tabs[0].dataset.targetTab);
    }
  }

  split.querySelector('[data-acct-mobile-back]')?.addEventListener('click', () => {
    split.classList.remove('show-detail');
    if (location.hash.startsWith('#account-')) history.pushState(null, '', location.pathname + location.search);
  });

  const fromLocation = () => {
    const ref = refFromLocation();
    if (ref && (panels.some((p) => p.dataset.acctPanel === ref) || panels.some((p) => p.dataset.legacyId === ref))) {
      applySelection(ref, { openMobileDetail: true });
    } else {
      applySelection(panels[0].dataset.acctPanel, {});
      if (!location.hash && mobileMq.matches) split.classList.remove('show-detail');
    }
  };
  window.addEventListener('hashchange', fromLocation);
  window.addEventListener('popstate', fromLocation);
  mobileMq.addEventListener('change', (e) => { if (!e.matches) split.classList.remove('show-detail'); });

  const observer = new MutationObserver(() => syncLeftSummary());
  panels.forEach((p) => observer.observe(p, { subtree: true, childList: true, characterData: true, attributes: true, attributeFilter: ['class', 'hidden'] }));

  fromLocation();
})();
