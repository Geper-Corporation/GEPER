// A small, safe Markdown renderer for model answers and reports. It builds DOM
// nodes directly (never HTML strings), allows only http, https and mailto links,
// and tolerates unfinished Markdown while an answer is still streaming.
import { h, icon } from './dom.js';

const SAFE_URL = /^(https?:|mailto:)/i;
const FENCE = /^\s{0,3}(`{3,}|~{3,})\s*([\w+#.-]*)\s*$/;
const HEADING = /^\s{0,3}(#{1,6})\s+(.*?)\s*#*\s*$/;
const RULE = /^\s{0,3}([-*_])(\s*\1){2,}\s*$/;
const QUOTE = /^\s{0,3}>\s?/;
const ITEM = /^(\s*)([-*+]|\d{1,9}[.)])\s+(.*)$/;
const TABLE_RULE = /^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)*\|?\s*$/;
const INLINE = new RegExp([
  /(`+)([^`]|[^`][\s\S]*?[^`])\1(?!`)/.source,                // 1,2 code
  /\[([^\]\n]+)\]\(([^)\s]+)(?:\s+"[^"]*")?\)/.source,          // 3,4 link
  /(https?:\/\/[^\s<>()]+[^\s<>().,;:!?'"])/.source,           // 5 bare URL
  /\*\*(?=\S)([\s\S]*?\S)\*\*/.source,                          // 6 bold
  /__(?=\S)([\s\S]*?\S)__/.source,                              // 7 bold
  /~~(?=\S)([\s\S]*?\S)~~/.source,                              // 8 strike
  /\*(?=[^\s*])([\s\S]*?[^\s*])\*/.source,                      // 9 italic
  /(?<![\w])_(?=[^\s_])([\s\S]*?[^\s_])_(?![\w])/.source,       // 10 italic
].join('|'), 'g');

export function renderMarkdown(source, { copy } = {}) {
  const root = h('div', { class: 'md' });
  const lines = String(source ?? '').replace(/\r\n?/g, '\n').split('\n');
  blocks(lines, root, copy);
  return root;
}

function blocks(lines, parent, copy) {
  let i = 0;
  while (i < lines.length) {
    const line = lines[i];
    if (!line.trim()) { i += 1; continue; }

    const fence = line.match(FENCE);
    if (fence) {
      const body = [];
      i += 1;
      while (i < lines.length && !lines[i].trim().startsWith(fence[1])) body.push(lines[i++]);
      i += 1;
      parent.append(codeBlock(fence[2], body.join('\n'), copy));
      continue;
    }
    const heading = line.match(HEADING);
    if (heading) {
      const level = Math.min(heading[1].length + 1, 4);
      parent.append(h(`h${level}`, null, inline(heading[2])));
      i += 1;
      continue;
    }
    if (RULE.test(line)) { parent.append(h('hr')); i += 1; continue; }
    if (QUOTE.test(line)) {
      const body = [];
      while (i < lines.length && QUOTE.test(lines[i])) body.push(lines[i++].replace(QUOTE, ''));
      const quote = h('blockquote');
      blocks(body, quote, copy);
      parent.append(quote);
      continue;
    }
    if (line.includes('|') && i + 1 < lines.length && TABLE_RULE.test(lines[i + 1])) {
      const rows = [line];
      i += 2;
      while (i < lines.length && lines[i].includes('|') && lines[i].trim()) rows.push(lines[i++]);
      parent.append(table(rows, lines[i - rows.length]));
      continue;
    }
    if (ITEM.test(line)) {
      i = list(lines, i, parent, copy);
      continue;
    }
    const para = [];
    while (i < lines.length && lines[i].trim() && !startsBlock(lines, i)) para.push(lines[i++].trim());
    if (!para.length) para.push(lines[i++].trim());
    const p = h('p');
    para.forEach((text, n) => { if (n) p.append(h('br')); p.append(...inline(text)); });
    parent.append(p);
  }
}

function startsBlock(lines, i) {
  const line = lines[i];
  return FENCE.test(line) || HEADING.test(line) || RULE.test(line) || QUOTE.test(line) || ITEM.test(line)
    || (line.includes('|') && i + 1 < lines.length && TABLE_RULE.test(lines[i + 1]));
}

function list(lines, start, parent, copy) {
  const first = lines[start].match(ITEM);
  const base = first[1].length;
  const ordered = /\d/.test(first[2]);
  const el = h(ordered ? 'ol' : 'ul');
  if (ordered && parseInt(first[2], 10) !== 1) el.setAttribute('start', parseInt(first[2], 10));
  let i = start;
  let item = null;
  let nested = [];
  const flush = () => {
    if (item && nested.length) {
      const indent = Math.min(...nested.filter((l) => l.trim()).map((l) => l.match(/^\s*/)[0].length));
      blocks(nested.map((l) => l.slice(indent)), item, copy);
    }
    nested = [];
  };
  while (i < lines.length) {
    const line = lines[i];
    const match = line.match(ITEM);
    if (match && match[1].length <= base) {
      if (/\d/.test(match[2]) !== ordered) break;
      flush();
      item = h('li', null, inline(match[3]));
      el.append(item);
      i += 1;
    } else if (line.trim() && (/^\s/.test(line) || match)) {
      nested.push(line);
      i += 1;
    } else if (!line.trim() && i + 1 < lines.length && /^\s+\S/.test(lines[i + 1])) {
      i += 1;
    } else {
      break;
    }
  }
  flush();
  parent.append(el);
  return i;
}

function cells(row) {
  return row.trim().replace(/^\|/, '').replace(/\|$/, '').split(/(?<!\\)\|/).map((c) => c.trim().replace(/\\\|/g, '|'));
}

function table(rows) {
  const head = cells(rows[0]);
  const tbody = h('tbody', null, rows.slice(1).map((row) => {
    const values = cells(row);
    return h('tr', null, head.map((_, n) => h('td', null, inline(values[n] ?? ''))));
  }));
  return h('div', { class: 'table-wrap' },
    h('table', null, h('thead', null, h('tr', null, head.map((c) => h('th', null, inline(c))))), tbody));
}

function codeBlock(language, text, copy) {
  const tools = copy ? h('button', {
    type: 'button', class: 'icon-btn icon-btn-sm', 'aria-label': 'Copy code', title: 'Copy code', onClick: () => copy(text),
  }, icon('copy', 15)) : null;
  return h('div', { class: 'codeblock' },
    h('div', { class: 'codeblock-head' }, h('span', null, language || 'text'), tools),
    h('pre', null, h('code', null, text)));
}

export function inline(text) {
  const nodes = [];
  let last = 0;
  // matchAll works on its own copy of the pattern, so the nested calls below
  // cannot disturb this loop's position.
  for (const m of String(text).matchAll(INLINE)) {
    if (m.index > last) nodes.push(text.slice(last, m.index));
    if (m[2] !== undefined) nodes.push(h('code', null, m[2]));
    else if (m[3] !== undefined) nodes.push(link(m[4], inline(m[3])));
    else if (m[5] !== undefined) nodes.push(link(m[5], [m[5]]));
    else if (m[6] !== undefined || m[7] !== undefined) nodes.push(h('strong', null, inline(m[6] ?? m[7])));
    else if (m[8] !== undefined) nodes.push(h('del', null, inline(m[8])));
    else nodes.push(h('em', null, inline(m[9] ?? m[10])));
    last = m.index + m[0].length;
  }
  if (last < text.length) nodes.push(text.slice(last));
  return nodes;
}

function link(url, children) {
  if (!SAFE_URL.test(url)) return h('span', null, children);
  return h('a', { href: url, target: '_blank', rel: 'noopener noreferrer', title: url }, children);
}
