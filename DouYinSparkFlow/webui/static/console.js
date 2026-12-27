(() => {
  const date = document.querySelector('.lite-date');
  if (date) date.textContent = new Intl.DateTimeFormat('zh-CN', {month:'long',day:'numeric',weekday:'short',timeZone:'Asia/Shanghai'}).format(new Date());
  // Settings tabs are managed solely by app-shell.js so desktop two-column layout
  // is not collapsed into a single hidden-nav panel.
  const retry = document.querySelectorAll('[data-lite-retry] button');
  if (window.HTMLDialogElement && document.getElementById('confirm-dialog')) {
    retry.forEach(b=>b.disabled=false);
    // Fail closed if the shared confirmation script did not load.
    retry.forEach(b=>b.form.addEventListener('submit',e=>e.preventDefault()));
    window.addEventListener('sparkflow:leave-approved',()=>retry.forEach(b=>b.disabled=true));
    window.addEventListener('pageshow',e=>{ if(e.persisted && retry.length) location.reload() });
  }
  const forms = document.querySelectorAll('#notify form[action="/settings/notifications/test"]');
  forms.forEach(f => {
    f.addEventListener('submit', event => {
      if (!window.confirm('将向已保存的机器人发送一条真实测试消息。确认继续？')) {
        event.preventDefault();
        event.stopImmediatePropagation();
      }
    }, true);
  });
})();

(() => {
  const home = document.querySelector('[data-lite-live]');
  if (!home) return;
  const fresh = home.querySelector('[data-fresh]');
  const rows = [...home.querySelectorAll('[data-ref]')];
  let loading = false;
  async function update(){
    if (document.hidden || loading) return;
    loading = true;
    try {
      const response = await fetch('/api/ops/overview',{cache:'no-store',headers:{Accept:'application/json'},signal:AbortSignal.timeout(12000)});
      if (!response.ok) throw Error();
      const {summary,accounts} = await response.json();
      const byRef = new Map(accounts.map(a=>[a.recordRef,a]));
      if (accounts.length!==rows.length || byRef.size!==rows.length ||
          rows.some(r=>!r.dataset.ref || byRef.get(r.dataset.ref)?.total!==Number(r.dataset.total))) {
        fresh.textContent='账号有变化，请刷新'; return;
      }
      if (!summary.total) return;
      const {confirmed,total,attention} = summary;
      home.querySelector('[data-head]').textContent = confirmed===total?'今日发送均已确认':attention?'有 '+attention+' 个目标需要处理':'今天还有 '+(total-confirmed)+' 个目标待确认';
      home.querySelector('[data-score]').textContent = confirmed+' / '+total;
      const progress = home.querySelector('.lite-progress');
      progress.setAttribute('aria-valuenow', String(confirmed));
      progress.querySelector('div').style.width = Math.min(100,Math.round(confirmed*1000/total)/10)+'%';
      fresh.textContent=rows.length+' 个启用账号';
      for (const r of rows) {
        const a = byRef.get(r.dataset.ref), ok = a.total>0 && a.confirmed===a.total;
        const result=r.querySelector('[data-result]');
        result.textContent=(ok?'已完成 ':'已确认 ')+a.confirmed+'/'+a.total;
        result.classList.toggle('lite-good',ok);
        r.querySelector('[data-desc]').textContent=a.state==='paused'?'已暂停':a.attention?'需处理':'今日记录';
      }
    } catch {fresh.textContent='更新延迟，请刷新'} finally { loading=false }
  }
  setInterval(update,30000);
  document.addEventListener('visibilitychange',update);
  window.addEventListener('pageshow',e=>{if(e.persisted)update()});
})();
