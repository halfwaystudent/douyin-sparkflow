(function () {
  var dialog = document.getElementById('v3-sheet-dialog');

  function activate(key, openMobile) {
    var rows = document.querySelectorAll('.v3-target-row');
    for (var i = 0; i < rows.length; i++) {
      rows[i].classList.toggle('is-active', rows[i].getAttribute('data-item-id') === key);
    }
    var panels = document.querySelectorAll('#v3-detail-desktop [data-detail-panel]');
    for (var j = 0; j < panels.length; j++) {
      panels[j].hidden = panels[j].getAttribute('data-detail-panel') !== key;
    }
    if (openMobile && dialog) {
      var mp = dialog.querySelectorAll('[data-mobile-panel]');
      for (var k = 0; k < mp.length; k++) {
        mp[k].hidden = mp[k].getAttribute('data-mobile-panel') !== key;
      }
      if (!dialog.open) dialog.showModal();
    }
  }

  document.addEventListener('click', function (e) {
    if (e.target.closest('form, a, input, button')) return;
    var row = e.target.closest('.v3-target-row');
    if (!row) return;
    var key = row.getAttribute('data-item-id');
    activate(key, window.matchMedia('(max-width: 899px)').matches);
  });

  document.addEventListener('keydown', function (e) {
    if (e.key !== 'Enter' && e.key !== ' ') return;
    var row = e.target.closest && e.target.closest('.v3-target-row');
    if (!row || e.target.closest('button, form, a')) return;
    e.preventDefault();
    activate(row.getAttribute('data-item-id'), window.matchMedia('(max-width: 899px)').matches);
  });

  if (dialog) {
    dialog.addEventListener('click', function (e) {
      if (e.target === dialog) dialog.close();
    });
    dialog.addEventListener('close', function () {
      // Keep desktop detail selection consistent.
    });
  }
})();
