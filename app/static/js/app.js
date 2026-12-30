/* 经营闭环 · 全局脚本：接口请求封装、页面通用交互（无第三方依赖） */
(function () {
  'use strict';

  var DB = {};

  DB.escapeHtml = function (value) {
    return String(value == null ? '' : value)
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;')
      .replace(/'/g, '&#39;');
  };

  /** 统一请求：parse JSON；非 2xx 抛出 {status, code, message} */
  DB.request = async function (method, url, opts) {
    opts = opts || {};
    var init = {
      method: method,
      credentials: 'same-origin',
      headers: { 'Accept': 'application/json' }
    };
    if (opts.json !== undefined) {
      init.headers['Content-Type'] = 'application/json';
      init.body = JSON.stringify(opts.json);
    } else if (opts.form) {
      init.body = opts.form;
    }
    var resp;
    try {
      resp = await fetch(url, init);
    } catch (err) {
      throw { status: 0, code: 'NETWORK_ERROR', message: '网络异常，请检查网络后重试' };
    }
    var data = null;
    var ct = resp.headers.get('content-type') || '';
    if (ct.indexOf('application/json') >= 0) {
      try { data = await resp.json(); } catch (err2) { data = null; }
    }
    if (!resp.ok) {
      var e = (data && typeof data === 'object') ? data : {};
      throw {
        status: resp.status,
        itemIndex:e.item_index, field:e.field, unmatched:e.unmatched_helpers, matched:e.matched_helpers,
        code: e.code || 'HTTP_ERROR',
        message: e.message || ('请求失败（' + resp.status + '）')
      };
    }
    return data;
  };

  DB.api = function (method, url, body) {
    return DB.request(method, url, body === undefined ? {} : { json: body });
  };

  DB.form = function (method, url, formData) {
    return DB.request(method, url, { form: formData });
  };

  DB.newId = function () {
    return Array.from(crypto.getRandomValues(new Uint8Array(16)), b => b.toString(16).padStart(2,'0')).join('');
  };

  // One ordered queue per editor. Reject stale writes from a second window.
  DB.draft = function (key, userid, initial, snapshot, status, onConflict) {
    const url = '/api/v1/drafts/' + key;
    let revision = initial.revision || null, timer, dirty = false, stopped = false;
    let chain = Promise.resolve(), pending;
    function message(text) { status.textContent = text; }
    function flush() {
      clearTimeout(timer);
      chain = chain.catch(() => {}).then(async () => {
        while (!stopped && (dirty || pending)) {
          if (!pending) {
            dirty = false;
            pending = JSON.parse(JSON.stringify({userid,previous:revision,body:{...snapshot(),revision:DB.newId()}}));
          }
          try {
            await DB.api('POST',url,pending);
            revision = pending.body.revision;
            pending = null;
            message('草稿已保存 · 保留 7 天');
          } catch(e) {
            message('草稿未保存 · ' + (e.message || '请重试'));
            if (e.status >= 400 && e.status < 500) { pending = null; dirty = true; }
            if (onConflict && ['DRAFT_CONFLICT','PROOF_CHANGED','WORK_CHANGED','ACCOUNT_CHANGED'].includes(e.code)) {
              onConflict(e);
            }
            throw e;
          }
        }
      });
      return chain;
    }
    function edit() {
      if (stopped) return;
      dirty = true;
      message('正在保存…');
      clearTimeout(timer);
      timer = setTimeout(() => flush().catch(() => {}),300);
    }
    function saveOnExit() {
      if (!stopped && dirty && !pending) {
        clearTimeout(timer);
        const body = JSON.stringify({userid,previous:revision,body:{...snapshot(),revision:DB.newId()}});
        fetch(url,{method:'POST',headers:{'Content-Type':'application/json'},body,keepalive:true}).catch(()=>{});
      }
    }
    window.addEventListener('pagehide',saveOnExit);
    window.addEventListener('pageshow',e => { if (e.persisted) location.reload(); });
    document.addEventListener('visibilitychange',() => {
      if (document.hidden && dirty) flush().catch(()=>{});
    });
    return {edit,flush,revision:()=>revision,unsaved:()=>!!(dirty || pending),stop:()=>{stopped=true;clearTimeout(timer);},
      committed:id=>{revision=id+'-done';pending=null;dirty=false;clearTimeout(timer);}};
  };

  DB.setBusy = function (btn, busy, busyText) {
    if (!btn) return;
    if (busy) {
      if (!btn.dataset.originalText) btn.dataset.originalText = btn.textContent;
      btn.disabled = true;
      btn.classList.add('is-busy');
      btn.setAttribute('aria-busy', 'true');
      if (busyText) btn.textContent = busyText;
    } else {
      btn.disabled = false;
      btn.classList.remove('is-busy');
      btn.removeAttribute('aria-busy');
      if (btn.dataset.originalText) btn.textContent = btn.dataset.originalText;
    }
  };

  DB.showError = function (el, msg) {
    if (!el) { window.alert(msg); return; }
    el.textContent = msg;
    el.hidden = false;
    if (el.scrollIntoView) el.scrollIntoView({ block: 'nearest' });
  };

  DB.clearError = function (el) {
    if (!el) return;
    el.textContent = '';
    el.hidden = true;
  };

  /** 跳转并携带顶部提示 */
  DB.go = function (url, notice) {
    if (!notice) { window.location.href = url; return; }
    var u = new URL(url, window.location.origin);
    u.searchParams.set('notice', notice);
    window.location.href = u.pathname + u.search;
  };

  DB.formatSize = function (bytes) {
    if (bytes == null) return '';
    if (bytes >= 1048576) return (bytes / 1048576).toFixed(1) + ' MB';
    return Math.max(1, Math.round(bytes / 1024)) + ' KB';
  };

  window.DB = DB;

  function onReady(fn) {
    if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', fn);
    else fn();
  }

  onReady(function () {
    // 筛选下拉变更后自动提交所在表单
    Array.prototype.forEach.call(document.querySelectorAll('[data-autosubmit]'), function (el) {
      el.addEventListener('change', function () {
        var form = el.closest('form');
        if (form) form.submit();
      });
    });

    // 中文文件选择：隐藏原生英文 Choose File，显示已选文件名
    Array.prototype.forEach.call(document.querySelectorAll('.file-picker'), function (wrap) {
      var input = wrap.querySelector('input[type="file"]');
      var nameEl = wrap.querySelector('.file-picker-name');
      if (!input || !nameEl) return;
      var emptyText = nameEl.getAttribute('data-empty') || '未选择文件';
      function syncName() {
        var files = input.files;
        if (!files || !files.length) {
          nameEl.textContent = emptyText;
          return;
        }
        if (files.length === 1) nameEl.textContent = files[0].name;
        else nameEl.textContent = '已选择 ' + files.length + ' 个文件';
      }
      input.addEventListener('change', syncName);
      syncName();
    });

    // 台账：未选统计口径时，统计日不改变列表
    var ledgerBucket = document.getElementById('ledgerBucket');
    var ledgerAsOf = document.getElementById('ledgerAsOf');
    var ledgerAsOfField = document.getElementById('ledgerAsOfField');
    var ledgerAsOfHint = document.getElementById('ledgerAsOfHint');
    var ledgerAsOfNotice = document.getElementById('ledgerAsOfNotice');
    function syncLedgerAsOf() {
      if (!ledgerBucket || !ledgerAsOf) return;
      var active = !!ledgerBucket.value;
      ledgerAsOf.disabled = !active;
      if (ledgerAsOfField) ledgerAsOfField.classList.toggle('is-inactive', !active);
      if (ledgerAsOfHint) {
        ledgerAsOfHint.textContent = active
          ? '统计日仅配合统计口径筛选清单。'
          : '未选统计口径时，统计日不改变列表。请先选择口径再改日期。';
      }
      if (ledgerAsOfNotice) ledgerAsOfNotice.hidden = active;
    }
    if (ledgerBucket) {
      ledgerBucket.addEventListener('change', syncLedgerAsOf);
      syncLedgerAsOf();
    }

    // 移动端默认折叠首页筛选条
    var homeFilters = document.getElementById('homeFilters');
    if (homeFilters && window.matchMedia && window.matchMedia('(max-width: 820px)').matches) {
      homeFilters.removeAttribute('open');
    }

    // 顶部提示条自动淡出
    var notice = document.getElementById('flashNotice');
    if (notice) {
      window.setTimeout(function () { notice.classList.add('is-fading'); }, 9000);
      window.setTimeout(function () { if (notice.parentNode) notice.parentNode.removeChild(notice); }, 9700);
    }
  });
})();

document.addEventListener('click', async function (event) {
  const btn = event.target.closest('[data-nudge]');
  if (!btn || btn.disabled) return;
  const status = btn.nextElementSibling;
  btn.disabled = true;
  status.textContent = '提交中…';
  try {
    const result = await DB.api('POST', '/api/v1/tasks/' + btn.dataset.nudge + '/nudge',
                                {version: Number(btn.dataset.version)});
    status.textContent = result.message;
  } catch (error) {
    status.textContent = error.message || '催办提交失败，请重试';
  } finally {
    btn.disabled = false;
  }
});
