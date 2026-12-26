(() => {
  const SETTINGS_TITLES = {
    messages: '消息与节奏',
    schedule: '全局发送设置',
    notify: '消息通知',
    ops: '调度与手动操作',
    system: '系统参数',
    passkeys: '登录安全',
    password: '登录安全',
    registration: '注册与邀请',
    users: '成员管理',
  };
  const settingsRoot = document.querySelector('[data-settings-tabs]');
  if (settingsRoot) {
    const isAdminPage = settingsRoot.querySelector('#users') !== null;
    const syncTitle = () => {
      const visible = [...settingsRoot.querySelectorAll('.settings-section')].find((p) => !p.hidden);
      const title = visible ? (SETTINGS_TITLES[visible.id] || visible.querySelector('h2')?.textContent || '设置') : (isAdminPage ? '管理设置' : '登录安全');
      const h1 = document.querySelector('.page.v3-page .page-title');
      if (h1 && h1.textContent !== title) h1.textContent = title;
      const crumb = document.querySelector('.v3-crumb strong');
      if (crumb && crumb.textContent !== title) crumb.textContent = title;
    };
    const later = () => { setTimeout(syncTitle, 0); setTimeout(syncTitle, 80); };
    settingsRoot.addEventListener('click', later);
    window.addEventListener('hashchange', later);
    window.addEventListener('popstate', later);
    window.matchMedia('(max-width: 1100px)').addEventListener('change', later);
    later();
  }
  const refreshIcons = () => { if (window.lucide) window.lucide.createIcons({ attrs: { 'aria-hidden': 'true' } }); };
  window.addEventListener('load', () => setTimeout(refreshIcons, 50));
})();
