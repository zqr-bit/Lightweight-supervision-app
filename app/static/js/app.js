/* 经营督办 · 全局脚本：接口请求封装、页面通用交互（无第三方依赖） */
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
