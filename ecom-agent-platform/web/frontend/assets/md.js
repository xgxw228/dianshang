/* 轻量 Markdown 渲染（报告用）：标题 / 表格 / 列表 / 粗体 / 行内代码 / 代码块 / 段落 */
(function () {
  const esc = (s) => String(s == null ? '' : s).replace(/[&<>"']/g, (c) => (
    { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));

  function inline(src) {
    let s = esc(src);
    s = s.replace(/`([^`]+)`/g, '<code>$1</code>');
    s = s.replace(/\*\*([^*]+)\*\*/g, '<strong>$1</strong>');
    return s;
  }

  function splitRow(line) {
    let s = line.trim();
    if (s.startsWith('|')) s = s.slice(1);
    if (s.endsWith('|')) s = s.slice(0, -1);
    return s.split('|').map((c) => c.trim());
  }

  function render(src) {
    const lines = String(src == null ? '' : src).replace(/\r\n/g, '\n').split('\n');
    const out = [];
    let i = 0;
    while (i < lines.length) {
      const line = lines[i];

      // 代码块
      if (/^```/.test(line.trim())) {
        const lang = line.trim().slice(3).trim();
        i += 1;
        const buf = [];
        while (i < lines.length && !/^```/.test(lines[i].trim())) { buf.push(lines[i]); i += 1; }
        i += 1;
        out.push(`<pre><code>${esc(buf.join('\n'))}</code></pre>`);
        continue;
      }

      // 表格
      if (/^\s*\|.*\|\s*$/.test(line) && i + 1 < lines.length && /^\s*\|[\s:|-]+\|\s*$/.test(lines[i + 1])) {
        const headers = splitRow(line);
        i += 2;
        const rows = [];
        while (i < lines.length && /^\s*\|.*\|\s*$/.test(lines[i])) { rows.push(splitRow(lines[i])); i += 1; }
        out.push('<div class="md-table-wrap"><table><thead><tr>'
          + headers.map((h) => `<th>${inline(h)}</th>`).join('')
          + '</tr></thead><tbody>'
          + rows.map((r) => '<tr>' + r.map((c) => `<td>${inline(c)}</td>`).join('') + '</tr>').join('')
          + '</tbody></table></div>');
        continue;
      }

      // 标题
      const hm = line.match(/^(#{1,6})\s+(.*)$/);
      if (hm) {
        const lvl = Math.min(6, hm[1].length + 1);
        out.push(`<h${lvl}>${inline(hm[2])}</h${lvl}>`);
        i += 1;
        continue;
      }

      // 无序列表
      if (/^\s*[-*]\s+/.test(line)) {
        const items = [];
        while (i < lines.length && /^\s*[-*]\s+/.test(lines[i])) {
          items.push(lines[i].replace(/^\s*[-*]\s+/, ''));
          i += 1;
        }
        out.push('<ul>' + items.map((t) => `<li>${inline(t)}</li>`).join('') + '</ul>');
        continue;
      }

      // 有序列表
      if (/^\s*\d+\.\s+/.test(line)) {
        const items = [];
        while (i < lines.length && /^\s*\d+\.\s+/.test(lines[i])) {
          items.push(lines[i].replace(/^\s*\d+\.\s+/, ''));
          i += 1;
        }
        out.push('<ol>' + items.map((t) => `<li>${inline(t)}</li>`).join('') + '</ol>');
        continue;
      }

      // 空行
      if (!line.trim()) { i += 1; continue; }

      // 段落
      const para = [];
      while (i < lines.length && lines[i].trim()
        && !/^(#{1,6})\s+/.test(lines[i])
        && !/^\s*[-*]\s+/.test(lines[i])
        && !/^\s*\d+\.\s+/.test(lines[i])
        && !/^\s*\|.*\|\s*$/.test(lines[i])
        && !/^```/.test(lines[i].trim())) {
        para.push(lines[i]);
        i += 1;
      }
      out.push(`<p>${para.map(inline).join('<br>')}</p>`);
    }
    return out.join('\n');
  }

  window.MitiaMarkdown = { render };
})();
