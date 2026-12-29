/* 米提亚跨境电商 Agent 平台 —— 前端渲染器（纯展示，无业务计算）。
   后端返回「块」JSON，本文件把块映射为 DOM 组件；所有交互都通过 POST /api/action 完成。 */
(function () {
  'use strict';
  const $ = (sel, root) => (root || document).querySelector(sel);
  const state = { nav: null, page: null, busy: false };
  let formUid = 0;

  function el(tag, cls, text) {
    const e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text !== undefined && text !== null) e.textContent = String(text);
    return e;
  }

  async function api(path, opts) {
    const res = await fetch(path, Object.assign({ headers: { 'Content-Type': 'application/json' } }, opts || {}));
    let data = null;
    try { data = await res.json(); } catch (e) { /* 非 JSON 响应 */ }
    if (!res.ok) {
      const msg = (data && ((data.toast && data.toast.text) || data.error)) || ('HTTP ' + res.status);
      throw new Error(msg);
    }
    return data;
  }

  function setLoading(on, text) {
    const box = $('#loading');
    if (!box) return;
    $('#loading-text').textContent = text || '加载中…';
    box.classList.toggle('hidden', !on);
    document.body.classList.toggle('busy', !!on);
  }

  function showToast(kind, text) {
    const box = $('#toasts');
    const t = el('div', 'toast ' + (kind || 'info'));
    const icons = { success: '✅', warning: '⚠️', error: '⛔', info: '💡' };
    t.appendChild(el('span', 'toast-ico', icons[kind || 'info'] || '💡'));
    t.appendChild(el('span', 'toast-text', text));
    const close = el('button', 'toast-close', '×');
    close.type = 'button';
    close.addEventListener('click', () => t.remove());
    t.appendChild(close);
    box.appendChild(t);
    setTimeout(() => { if (t.parentNode) t.remove(); }, 7000);
  }

  function triggerDownload(d) {
    const blob = new Blob([d.content || ''], { type: d.mime || 'application/octet-stream' });
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url; a.download = d.filename || 'download';
    document.body.appendChild(a); a.click();
    setTimeout(() => { URL.revokeObjectURL(url); a.remove(); }, 600);
  }

  /* ---------------- 导航与页面 ---------------- */
  function pageFromHash() {
    const m = (location.hash || '').match(/^#\/([\w-]+)/);
    return m ? m[1] : null;
  }

  function renderNav(meta) {
    const nav = $('#nav');
    nav.innerHTML = '';
    (meta.sections || []).forEach((sec) => {
      nav.appendChild(el('div', 'nav-section', sec.title));
      (sec.items || []).forEach((it) => {
        const btn = el('button', 'nav-item');
        btn.type = 'button';
        btn.dataset.page = it.key;
        btn.appendChild(el('span', 'nav-ico', it.icon));
        btn.appendChild(el('span', 'nav-label', it.label));
        btn.addEventListener('click', () => {
          if (window.innerWidth <= 1080) $('#sidebar').classList.remove('open');
          if (state.page === it.key) loadPage(it.key);
          else location.hash = '#/' + it.key;
        });
        nav.appendChild(btn);
      });
    });
  }

  function setActive(page) {
    document.querySelectorAll('.nav-item').forEach((b) => b.classList.toggle('active', b.dataset.page === page));
    let secTitle = '';
    if (state.nav) {
      for (const s of state.nav.sections || []) {
        if ((s.items || []).some((i) => i.key === page)) { secTitle = s.title; break; }
      }
    }
    $('#crumb-section').textContent = secTitle || '工作台';
    $('#crumb-page').textContent = (state.nav && state.nav.pages && state.nav.pages[page]) || page;
  }

  async function loadPage(page) {
    state.page = page;
    setActive(page);
    setLoading(true, '加载页面…');
    try {
      const data = await api('/api/page/' + encodeURIComponent(page));
      renderPage(data);
    } catch (e) {
      const content = $('#content');
      content.innerHTML = '';
      content.appendChild(el('div', 'alert alert-error', '加载页面失败：' + e.message));
    } finally {
      setLoading(false);
    }
  }

  function renderPage(data) {
    const content = $('#content');
    content.innerHTML = '';
    document.title = (data.title ? data.title + ' · ' : '') + '米提亚跨境电商 Agent 平台';
    (data.blocks || []).forEach((b) => {
      try { content.appendChild(renderBlock(b)); }
      catch (e) {
        const err = el('div', 'alert alert-error', '组件渲染失败（' + (b && b.type) + '）：' + e.message);
        content.appendChild(err);
      }
    });
    window.scrollTo({ top: 0 });
  }

  /* ---------------- 块渲染 ---------------- */
  function renderBlock(b) {
    if (!b || !b.type) return el('div', 'caption', '（空块）');
    switch (b.type) {
      case 'hero': return renderHero(b);
      case 'alert': return renderAlert(b);
      case 'metrics': return renderMetrics(b);
      case 'caption': return el('div', 'caption', b.text);
      case 'table': return renderTable(b);
      case 'markdown': { const d = el('div', 'md'); d.innerHTML = window.MitiaMarkdown.render(b.text); return d; }
      case 'code': return el('pre', 'code', b.text);
      case 'details': return renderDetails(b);
      case 'tabs': return renderTabs(b);
      case 'grid': return renderGrid(b);
      case 'chart': return renderChart(b);
      case 'json': return renderJson(b);
      case 'list': return renderList(b);
      case 'form': return renderForm(b);
      case 'actions': return renderActions(b);
      case 'divider': return el('hr', 'divider');
      default: return el('div', 'caption', '未知块类型：' + b.type);
    }
  }

  function renderHero(b) {
    const wrap = el('div', 'hero');
    const main = el('div', 'hero-main');
    main.appendChild(el('div', 'hero-tag', b.tag || 'MITIA WORKSPACE'));
    main.appendChild(el('h1', 'hero-title', b.title || ''));
    main.appendChild(el('p', 'hero-sub', b.subtitle || ''));
    wrap.appendChild(main);
    if (b.page_label) wrap.appendChild(el('div', 'hero-page', b.page_label));
    return wrap;
  }

  function renderAlert(b) {
    const icons = { success: '✅', warning: '⚠️', error: '⛔', info: '💡' };
    const kind = b.kind || 'info';
    const box = el('div', 'alert alert-' + kind);
    box.appendChild(el('span', 'alert-ico', icons[kind] || '💡'));
    box.appendChild(el('span', 'alert-text', b.text || ''));
    return box;
  }

  function renderMetrics(b) {
    const wrap = el('div', 'metrics');
    (b.items || []).forEach((it) => {
      const card = el('div', 'metric');
      card.appendChild(el('div', 'metric-label', it.label));
      card.appendChild(el('div', 'metric-value', (it.value === '' || it.value === undefined || it.value === null) ? '—' : it.value));
      if (it.delta) card.appendChild(el('div', 'metric-delta' + (it.tone ? ' ' + it.tone : ''), it.delta));
      wrap.appendChild(card);
    });
    return wrap;
  }

  function renderTable(b) {
    const card = el('div', 'card table-card');
    if (b.title) card.appendChild(el('div', 'table-title', b.title));
    const rows = b.rows || [];
    if (!rows.length) {
      card.appendChild(el('div', 'empty', b.empty || '暂无数据'));
      return card;
    }
    const wrap = el('div', 'table-wrap');
    if (b.max_height) wrap.style.maxHeight = b.max_height + 'px';
    const tbl = document.createElement('table');
    tbl.className = 'tbl';
    const thead = document.createElement('thead');
    const htr = document.createElement('tr');
    (b.columns || []).forEach((c) => htr.appendChild(el('th', '', c.label)));
    thead.appendChild(htr);
    tbl.appendChild(thead);
    const tbody = document.createElement('tbody');
    rows.forEach((r) => {
      const tr = document.createElement('tr');
      (b.columns || []).forEach((c) => {
        const td = document.createElement('td');
        const val = r[c.key];
        if (c.link && val) {
          const a = document.createElement('a');
          a.href = val; a.target = '_blank'; a.rel = 'noopener noreferrer'; a.textContent = c.link_text || '打开链接';
          td.appendChild(a);
        } else {
          td.textContent = (val === undefined || val === null || val === '') ? '—' : String(val);
        }
        tr.appendChild(td);
      });
      tbody.appendChild(tr);
    });
    tbl.appendChild(tbody);
    wrap.appendChild(tbl);
    card.appendChild(wrap);
    return card;
  }

  function renderDetails(b) {
    const d = document.createElement('details');
    d.className = 'details card';
    if (b.open) d.open = true;
    const s = document.createElement('summary');
    s.textContent = b.label || '详情';
    d.appendChild(s);
    const body = el('div', 'details-body');
    (b.blocks || []).forEach((bl) => body.appendChild(renderBlock(bl)));
    d.appendChild(body);
    return d;
  }

  function renderTabs(b) {
    const wrap = el('div', 'tabs');
    const bar = el('div', 'tab-bar');
    const panes = [];
    (b.tabs || []).forEach((tb, idx) => {
      const btn = el('button', 'tab-btn' + (idx === 0 ? ' active' : ''), tb.label);
      btn.type = 'button';
      btn.addEventListener('click', () => {
        bar.querySelectorAll('.tab-btn').forEach((x) => x.classList.remove('active'));
        panes.forEach((p) => p.classList.remove('active'));
        btn.classList.add('active');
        panes[idx].classList.add('active');
      });
      bar.appendChild(btn);
      const pane = el('div', 'tab-pane' + (idx === 0 ? ' active' : ''));
      (tb.blocks || []).forEach((bl) => pane.appendChild(renderBlock(bl)));
      panes.push(pane);
    });
    wrap.appendChild(bar);
    panes.forEach((p) => wrap.appendChild(p));
    return wrap;
  }

  function renderGrid(b) {
    const wrap = el('div', 'grid-2');
    const cols = b.columns || 2;
    if (cols !== 2) wrap.style.gridTemplateColumns = 'repeat(' + cols + ', minmax(0, 1fr))';
    (b.blocks || []).forEach((bl) => wrap.appendChild(renderBlock(bl)));
    return wrap;
  }

  function renderChart(b) {
    const card = el('div', 'card chart-card');
    if (b.title) card.appendChild(el('div', 'chart-title', b.title));
    const holder = el('div', 'chart-body');
    holder.innerHTML = window.MitiaCharts.render(b);
    card.appendChild(holder);
    return card;
  }

  function renderJson(b) {
    const card = el('div', 'card json-card');
    if (b.title) card.appendChild(el('div', 'table-title', b.title));
    const pre = el('pre', '', JSON.stringify(b.data, null, 2));
    card.appendChild(pre);
    return card;
  }

  function renderList(b) {
    const wrap = el(b.ordered ? 'ol' : 'ul', 'list-card');
    (b.items || []).forEach((it) => {
      if (it && typeof it === 'object') wrap.appendChild(el('li', '', JSON.stringify(it)));
      else wrap.appendChild(el('li', '', it));
    });
    return wrap;
  }

  /* ---------------- 表单 / 动作 ---------------- */
  function renderField(f) {
    if (f.type === 'hidden') {
      const inp = document.createElement('input');
      inp.type = 'hidden'; inp.name = f.name; inp.value = f.value == null ? '' : String(f.value);
      inp.dataset.ftype = 'hidden';
      return inp;
    }
    const wrap = el('div', 'field' + (f.type === 'checkbox' ? ' field-check' : ''));
    if (f.span && f.span > 1) wrap.classList.add('span-' + f.span);
    const fid = 'f_' + (++formUid);
    if (f.type === 'checkbox') {
      const inp = document.createElement('input');
      inp.type = 'checkbox'; inp.id = fid; inp.name = f.name;
      inp.checked = !!f.value; inp.dataset.ftype = 'checkbox';
      if (f.disabled) inp.disabled = true;
      wrap.appendChild(inp);
      const lbl = el('label', 'field-label', f.label);
      lbl.htmlFor = fid;
      wrap.appendChild(lbl);
      if (f.help) wrap.appendChild(el('div', 'field-help', f.help));
      return wrap;
    }
    if (f.label) {
      const lbl = el('label', 'field-label', f.label);
      lbl.htmlFor = fid;
      wrap.appendChild(lbl);
    }
    let inp;
    if (f.type === 'select') {
      inp = document.createElement('select');
      inp.id = fid; inp.name = f.name;
      (f.options || []).forEach((o) => {
        const opt = document.createElement('option');
        opt.value = o.value; opt.textContent = o.label;
        if (String(o.value) === String(f.value)) opt.selected = true;
        inp.appendChild(opt);
      });
    } else if (f.type === 'textarea') {
      inp = document.createElement('textarea');
      inp.id = fid; inp.name = f.name; inp.value = f.value == null ? '' : String(f.value);
      inp.dataset.ftype = 'textarea';
    } else if (f.type === 'file') {
      inp = document.createElement('input');
      inp.type = 'file'; inp.id = fid; inp.name = f.name;
      if (f.accept) inp.accept = f.accept;
      inp.dataset.ftype = 'file';
    } else {
      inp = document.createElement('input');
      inp.id = fid; inp.name = f.name;
      const t = f.type === 'number' ? 'number' : (f.type === 'date' ? 'date' : 'text');
      inp.type = t;
      inp.dataset.ftype = t;
      if (f.value !== undefined && f.value !== null) inp.value = f.value;
      if (t === 'number') {
        if (f.min != null) inp.min = f.min;
        if (f.max != null) inp.max = f.max;
        inp.step = f.step != null ? f.step : 'any';
      }
    }
    if (f.placeholder) inp.placeholder = f.placeholder;
    if (f.disabled) inp.disabled = true;
    wrap.appendChild(inp);
    if (f.help) wrap.appendChild(el('div', 'field-help', f.help));
    return wrap;
  }

  function renderForm(b) {
    const form = el('form', 'card form-card');
    form.noValidate = true;
    form.dataset.formId = b.id || '';
    form.dataset.live = b.live ? '1' : '';
    form.dataset.auto = b.auto_action || '';
    if (b.title) form.appendChild(el('h3', 'form-title', b.title));
    if (b.description) form.appendChild(el('div', 'caption', b.description));
    const box = el('div', b.layout === 'inline' ? 'form-inline' : 'form-grid');
    let lastGroup = null;
    (b.fields || []).forEach((f) => {
      if (f.group && f.group !== lastGroup && f.type !== 'hidden') {
        box.appendChild(el('div', 'field group-head', f.group));
        lastGroup = f.group;
      }
      box.appendChild(renderField(f));
    });
    form.appendChild(box);
    const btns = el('div', 'form-buttons');
    (b.buttons || []).forEach((btn) => {
      const bt = el('button', 'btn btn-' + (btn.kind || 'primary') + (btn.full ? ' full' : ''), btn.label);
      bt.type = 'button';
      bt.dataset.action = btn.action;
      bt.dataset.payload = JSON.stringify(btn.payload || {});
      bt.addEventListener('click', () => submitForm(form, bt));
      btns.appendChild(bt);
    });
    if (btns.childNodes.length) form.appendChild(btns);
    if (form.dataset.live === '1' && form.dataset.auto) {
      form.querySelectorAll('input,select,textarea').forEach((inp) => {
        if (inp.type === 'file' || inp.type === 'hidden') return;
        inp.addEventListener('change', () => submitForm(form, null, form.dataset.auto));
      });
    }
    form.addEventListener('submit', (ev) => ev.preventDefault());
    form.addEventListener('keydown', (ev) => {
      if (ev.key === 'Enter' && ev.target.tagName === 'INPUT' && ev.target.type !== 'file' && ev.target.type !== 'checkbox') {
        ev.preventDefault();
        const first = form.querySelector('.form-buttons .btn-primary') || form.querySelector('.form-buttons .btn');
        if (first) submitForm(form, first);
      }
    });
    return form;
  }

  function renderActions(b) {
    const wrap = el('div', 'actions-row');
    if (b.align === 'center') wrap.style.justifyContent = 'center';
    (b.buttons || []).forEach((btn) => {
      const bt = el('button', 'btn btn-' + (btn.kind || 'primary') + (btn.full ? ' full' : ''), btn.label);
      bt.type = 'button';
      bt.addEventListener('click', () => postAction(btn.action, btn.payload || {}, { btn: bt }));
      wrap.appendChild(bt);
    });
    return wrap;
  }

  async function collectForm(form) {
    const out = {};
    for (const inp of Array.from(form.querySelectorAll('input,select,textarea'))) {
      const name = inp.name;
      if (!name) continue;
      const ft = inp.dataset.ftype || '';
      if (ft === 'file' || inp.type === 'file') {
        const file = inp.files && inp.files[0];
        out[name] = file ? { filename: file.name, content: await file.text() } : null;
      } else if (inp.type === 'checkbox') {
        out[name] = inp.checked;
      } else if (ft === 'number' || inp.type === 'number') {
        out[name] = inp.value === '' ? null : Number(inp.value);
      } else {
        out[name] = inp.value;
      }
    }
    return out;
  }

  async function submitForm(form, btn, overrideAction) {
    if (state.busy) return;
    const vals = await collectForm(form);
    let action, payload;
    if (overrideAction) {
      action = overrideAction;
      payload = vals;
    } else {
      action = btn.dataset.action;
      payload = Object.assign(vals, JSON.parse(btn.dataset.payload || '{}'));
    }
    await postAction(action, payload, { btn });
  }

  async function postAction(action, payload, opts) {
    if (state.busy) return;
    state.busy = true;
    const btn = opts && opts.btn;
    if (btn) { btn.disabled = true; btn.classList.add('is-busy'); }
    setLoading(true, '处理中…');
    try {
      const res = await api('/api/action', { method: 'POST', body: JSON.stringify({ action: action, payload: payload || {} }) });
      if (res.download) triggerDownload(res.download);
      if (res.toast) showToast(res.toast.kind || 'info', res.toast.text || '');
      if (res.navigate) {
        const target = res.navigate;
        if (pageFromHash() === target) await loadPage(target);
        else location.hash = '#/' + target;
      } else {
        await loadPage(state.page);
      }
    } catch (e) {
      showToast('error', '操作失败：' + e.message);
    } finally {
      state.busy = false;
      if (btn) { btn.disabled = false; btn.classList.remove('is-busy'); }
      setLoading(false);
    }
  }

  /* ---------------- 启动 ---------------- */
  async function init() {
    try {
      const meta = await api('/api/meta/nav');
      state.nav = meta;
      renderNav(meta);
      $('#clear-cache-btn').addEventListener('click', (ev) => postAction('m1_clear_cache', {}, { btn: ev.currentTarget }));
      $('#menu-btn').addEventListener('click', () => $('#sidebar').classList.toggle('open'));
      window.addEventListener('hashchange', () => {
        const p = pageFromHash();
        if (p && p !== state.page) loadPage(p);
      });
      const first = pageFromHash() || meta.default_page;
      await loadPage(first);
    } catch (e) {
      const content = $('#content');
      content.innerHTML = '';
      content.appendChild(el('div', 'alert alert-error', '平台初始化失败：' + e.message));
    }
  }

  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', init);
  else init();
})();
