/* 轻量 SVG 图表（无第三方依赖）：line / bar / hbar / histogram */
(function () {
  const esc = (s) => String(s == null ? '' : s).replace(/[&<>"']/g, (c) => (
    { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));

  function fmtNum(v) {
    if (v === null || v === undefined || isNaN(v)) return '—';
    const n = Number(v);
    if (Math.abs(n) >= 1000) return n.toLocaleString('en-US', { maximumFractionDigits: 1 });
    return String(Math.round(n * 100) / 100);
  }

  function niceMax(v) {
    if (!isFinite(v) || v <= 0) return 1;
    const p = Math.pow(10, Math.floor(Math.log10(v)));
    const d = v / p;
    const m = d <= 1 ? 1 : d <= 2 ? 2 : d <= 5 ? 5 : 10;
    return m * p;
  }

  function yAxis(P, W, H, yMax, yMin, ticks, unit) {
    let s = '';
    for (let i = 0; i <= ticks; i++) {
      const val = yMin + (yMax - yMin) * i / ticks;
      const yy = P.t + (H - P.t - P.b) * (1 - i / ticks);
      s += `<line class="chart-grid-line" x1="${P.l}" y1="${yy}" x2="${W - P.r}" y2="${yy}"></line>`;
      s += `<text class="chart-axis-text" x="${P.l - 6}" y="${yy + 4}" text-anchor="end">${esc(fmtNum(val))}${esc(unit || '')}</text>`;
    }
    return s;
  }

  function line(b) {
    const W = 560, H = 250, P = { l: 44, r: 16, t: 24, b: 40 };
    const vals = (b.values || []).map(Number);
    const labels = b.labels || [];
    const n = vals.length;
    if (!n) return '<div class="empty">暂无数据</div>';
    const yMin = b.y_min != null ? Number(b.y_min) : 0;
    const yMax = b.y_max != null ? Number(b.y_max) : niceMax(Math.max(...vals, 0) * 1.1);
    const X = (i) => P.l + (n <= 1 ? (W - P.l - P.r) / 2 : i * (W - P.l - P.r) / (n - 1));
    const Y = (v) => P.t + (H - P.t - P.b) * (1 - (v - yMin) / ((yMax - yMin) || 1));
    let s = `<svg viewBox="0 0 ${W} ${H}" role="img" aria-label="${esc(b.title)}">`;
    s += yAxis(P, W, H, yMax, yMin, 4, '');
    s += `<line class="chart-axis-line" x1="${P.l}" y1="${H - P.b}" x2="${W - P.r}" y2="${H - P.b}"></line>`;
    const pts = vals.map((v, i) => [X(i), Y(v)]);
    const d = pts.map((p, i) => `${i ? 'L' : 'M'}${p[0].toFixed(1)},${p[1].toFixed(1)}`).join(' ');
    const baseY = H - P.b;
    s += `<path class="chart-area" d="${d} L${pts[n - 1][0].toFixed(1)},${baseY} L${pts[0][0].toFixed(1)},${baseY} Z"></path>`;
    s += `<path class="chart-line" d="${d}"></path>`;
    pts.forEach((p) => { s += `<circle class="chart-dot" cx="${p[0].toFixed(1)}" cy="${p[1].toFixed(1)}" r="3.2"></circle>`; });
    const step = Math.max(1, Math.ceil(n / 7));
    labels.forEach((lb, i) => {
      if (i % step !== 0 && i !== n - 1) return;
      s += `<text class="chart-axis-text" x="${X(i).toFixed(1)}" y="${H - P.b + 16}" text-anchor="middle">${esc(lb)}</text>`;
    });
    if (b.y_label) s += `<text class="chart-axis-text" x="12" y="${P.t - 8}">${esc(b.y_label)}</text>`;
    if (b.x_label) s += `<text class="chart-axis-text" x="${W - P.r}" y="${H - 6}" text-anchor="end">${esc(b.x_label)}</text>`;
    s += '</svg>';
    return s;
  }

  function bar(b) {
    const labels = b.labels || [];
    const vals = (b.values || []).map(Number);
    const n = Math.max(labels.length, vals.length, 1);
    const W = 560, H = 240, P = { l: 44, r: 16, t: 26, b: 34 };
    const yMax = b.y_max != null ? Number(b.y_max) : niceMax(Math.max(...vals, 0) * 1.15);
    const bw = (W - P.l - P.r) / n;
    const barW = Math.min(64, bw * 0.56);
    let s = `<svg viewBox="0 0 ${W} ${H}" role="img" aria-label="${esc(b.title)}">`;
    s += yAxis(P, W, H, yMax, 0, 4, '');
    for (let i = 0; i < n; i++) {
      const v = vals[i] || 0;
      const h = (H - P.t - P.b) * (v / (yMax || 1));
      const x = P.l + bw * i + (bw - barW) / 2;
      const y = H - P.b - h;
      const cls = i === 1 ? 'chart-bar alt' : (i === 2 ? 'chart-bar alt2' : 'chart-bar');
      s += `<rect class="${cls}" x="${x.toFixed(1)}" y="${y.toFixed(1)}" width="${barW.toFixed(1)}" height="${Math.max(0, h).toFixed(1)}" rx="6"></rect>`;
      s += `<text class="chart-value-text" x="${(x + barW / 2).toFixed(1)}" y="${(y - 6).toFixed(1)}" text-anchor="middle">${esc(fmtNum(v))}</text>`;
      s += `<text class="chart-label-text" x="${(x + barW / 2).toFixed(1)}" y="${H - P.b + 18}" text-anchor="middle">${esc(labels[i] || '')}</text>`;
    }
    s += '</svg>';
    return s;
  }

  function hbar(b) {
    const labels = b.labels || [];
    const vals = (b.values || []).map(Number);
    const n = Math.max(labels.length, 1);
    const rowH = 30;
    const W = 560, P = { l: 96, r: 46, t: 14, b: 14 };
    const H = P.t + P.b + rowH * n;
    const maxV = b.x_max != null ? Number(b.x_max) : niceMax(Math.max(...vals, 0));
    const barMax = W - P.l - P.r;
    let s = `<svg viewBox="0 0 ${W} ${H}" role="img" aria-label="${esc(b.title)}">`;
    for (let i = 0; i < labels.length; i++) {
      const v = vals[i] || 0;
      const y = P.t + i * rowH;
      const w = Math.max(0, barMax * (v / (maxV || 1)));
      s += `<text class="chart-label-text" x="${P.l - 10}" y="${y + 18}" text-anchor="end">${esc(labels[i])}</text>`;
      s += `<rect x="${P.l}" y="${y + 6}" width="${barMax}" height="16" rx="8" fill="#f1f4f9"></rect>`;
      s += `<rect class="chart-bar" x="${P.l}" y="${y + 6}" width="${w.toFixed(1)}" height="16" rx="8"></rect>`;
      s += `<text class="chart-value-text" x="${(P.l + w + 8).toFixed(1)}" y="${y + 18}">${esc(fmtNum(v))}</text>`;
    }
    s += '</svg>';
    return s;
  }

  function histogram(b) {
    const vals = (b.values || []).map(Number).filter((v) => isFinite(v));
    if (!vals.length) return '<div class="empty">暂无数据</div>';
    const bins = Math.max(1, Number(b.bins || 8));
    const min = Math.min(...vals), max = Math.max(...vals);
    const span = (max - min) || 1;
    const counts = new Array(bins).fill(0);
    vals.forEach((v) => {
      let idx = Math.floor((v - min) / span * bins);
      if (idx >= bins) idx = bins - 1;
      if (idx < 0) idx = 0;
      counts[idx] += 1;
    });
    const labels = [];
    for (let i = 0; i < bins; i++) labels.push(fmtNum(min + span * i / bins));
    return bar({ title: b.title, labels, values: counts, y_max: niceMax(Math.max(...counts, 1)) });
  }

  function render(b) {
    switch (b.chart) {
      case 'line': return line(b);
      case 'hbar': return hbar(b);
      case 'histogram': return histogram(b);
      case 'bar':
      default: return bar(b);
    }
  }

  window.MitiaCharts = { render };
})();
