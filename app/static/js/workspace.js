(function () {
  'use strict';
  const profile = document.querySelector('.identity');
  const filters = document.querySelector('#homeFilters');
  for (const disclosure of [profile, filters]) {
    if (!disclosure) continue;
    document.addEventListener('click', e => {
      if (!disclosure.contains(e.target)) disclosure.open = false;
    });
    disclosure.addEventListener('keydown', e => {
      if (e.key === 'Escape') {
        disclosure.open = false;
        disclosure.querySelector('summary').focus();
      }
    });
  }
  const search = document.getElementById('findTask');
  if (search) {
    const rows = Array.from(document.querySelectorAll('.todo-item'));
    const result = document.querySelector('.match-count');
    function filter() {
      const text = search.value.trim().toLowerCase();
      let matches = 0;
      rows.forEach(row => {
        row.hidden = !row.textContent.toLowerCase().includes(text);
        if (!row.hidden) matches++;
      });
      result.hidden = !text || !rows.length;
      result.textContent = matches ? '找到 ' + matches + ' 项' : '当前列表没有匹配项，试试部门或事项编号';
    }
    search.oninput = filter;
    window.addEventListener('pageshow',filter);
    search.addEventListener('keydown', e => {
      if (e.key === 'Enter') { e.preventDefault(); search.blur(); }
    });
  }
  document.querySelectorAll('.nav-link.active,.tab.active,.seg-btn.active')
    .forEach(el => el.setAttribute('aria-current','page'));
  DB.confirmDecision = function (title, action, subject, note) {
    if (!window.HTMLDialogElement) return Promise.resolve(window.confirm(title));
    return new Promise(resolve => {
      const el = document.createElement('dialog');
      el.className = 'decision';
      el.setAttribute('aria-labelledby', 'decisionTitle');
      el.innerHTML = '<form method="dialog"><h2 id="decisionTitle"></h2><p></p><blockquote></blockquote><div><button class="btn btn-outline" value="cancel" autofocus>返回修改</button><button class="btn btn-primary" value="ok"></button></div></form>';
      el.querySelector('h2').textContent = title;
      el.querySelector('p').textContent = subject;
      el.querySelector('blockquote').textContent = note || '';
      const ok = el.querySelector('[value="ok"]');
      ok.textContent = action;
      if (action.includes('退回')) ok.classList.add('return-confirm');
      el.addEventListener('close', () => {
        el.remove();
        resolve(el.returnValue === 'ok');
      }, {once: true});
      document.body.appendChild(el);
      el.showModal();
    });
  };
}());
