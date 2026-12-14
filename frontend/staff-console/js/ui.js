// Small HTML building blocks shared by every screen. Pure functions returning strings.
import { esc } from "./util.js";

export function page(title, body, { lede = "", actions = "", draft = false } = {}) {
  return `<header class="page-head">
      <div><h1 id="page-title" tabindex="-1">${esc(title)}</h1>${lede ? `<p class="lede">${esc(lede)}</p>` : ""}</div>
      ${actions ? `<div class="page-actions">${actions}</div>` : ""}
    </header>
    ${draft ? draftBanner() : ""}
    ${body}`;
}

export function draftBanner(text = "Draft. Not a released clinical report.") {
  return `<p class="draft-banner" role="note">${esc(text)}</p>`;
}

export function notice(text, tone = "info") {
  if (!text) return "";
  return `<p class="notice notice-${esc(tone)}"${tone === "danger" ? ' role="alert"' : ""}>${esc(text)}</p>`;
}

export function badge(text, tone = "neutral") {
  return `<span class="badge badge-${esc(tone)}">${esc(text)}</span>`;
}

export function empty(text) {
  return `<p class="empty">${esc(text)}</p>`;
}

// cols: [{key, label, render?(row) -> html, className?}]
export function table(cols, rows, { caption = "", emptyText = "Nothing to show." } = {}) {
  if (!rows || rows.length === 0) return empty(emptyText);
  const head = cols.map((c) => `<th scope="col"${c.className ? ` class="${esc(c.className)}"` : ""}>${esc(c.label)}</th>`).join("");
  const body = rows
    .map((r) => `<tr>${cols.map((c) => `<td${c.className ? ` class="${esc(c.className)}"` : ""}>${c.render ? c.render(r) : esc(r[c.key])}</td>`).join("")}</tr>`)
    .join("");
  return `<div class="table-wrap"><table>${caption ? `<caption>${esc(caption)}</caption>` : ""}<thead><tr>${head}</tr></thead><tbody>${body}</tbody></table></div>`;
}

export function dl(pairs) {
  const items = pairs.filter(Boolean).map(([k, v]) => `<div><dt>${esc(k)}</dt><dd>${v}</dd></div>`).join("");
  return `<dl class="facts">${items}</dl>`;
}

export function link(href, text) {
  return `<a href="${esc(href)}">${esc(text)}</a>`;
}

export function shortId(id) {
  const s = String(id || "");
  return s.length > 8 ? s.slice(0, 8) : s;
}

export function idLink(base, id) {
  if (!id) return "Not recorded";
  return `<a href="#/${esc(base)}/${encodeURIComponent(String(id))}" title="${esc(id)}"><code>${esc(shortId(id))}</code></a>`;
}

export function pager({ total = 0, limit = 50, offset = 0 } = {}, hrefFor) {
  if (total <= limit) return "";
  const from = offset + 1;
  const to = Math.min(offset + limit, total);
  const prev = offset > 0 ? `<a class="btn" href="${esc(hrefFor(Math.max(0, offset - limit)))}">Previous</a>` : "";
  const next = offset + limit < total ? `<a class="btn" href="${esc(hrefFor(offset + limit))}">Next</a>` : "";
  return `<nav class="pager" aria-label="Pages"><span>${from} to ${to} of ${total}</span>${prev}${next}</nav>`;
}

export function field(name, labelText, opts = {}) {
  const { type = "text", value = "", required = false, hint = "", options = null, rows = 3, autocomplete = "", maxlength = "", inputmode = "" } = opts;
  const id = `f-${name}`;
  const desc = hint ? ` aria-describedby="${id}-hint"` : "";
  const req = required ? " required" : "";
  let control;
  if (options) {
    control = `<select id="${id}" name="${esc(name)}"${req}${desc}>${options
      .map((o) => {
        const [v, l] = Array.isArray(o) ? o : [o, o];
        return `<option value="${esc(v)}"${String(v) === String(value) ? " selected" : ""}>${esc(l)}</option>`;
      })
      .join("")}</select>`;
  } else if (type === "textarea") {
    control = `<textarea id="${id}" name="${esc(name)}" rows="${rows}"${req}${desc}${maxlength ? ` maxlength="${esc(maxlength)}"` : ""}>${esc(value)}</textarea>`;
  } else {
    control = `<input id="${id}" name="${esc(name)}" type="${esc(type)}" value="${esc(value)}"${req}${desc}${autocomplete ? ` autocomplete="${esc(autocomplete)}"` : ""}${maxlength ? ` maxlength="${esc(maxlength)}"` : ""}${inputmode ? ` inputmode="${esc(inputmode)}"` : ""}>`;
  }
  return `<div class="field"><label for="${id}">${esc(labelText)}${required ? "" : ' <span class="optional">(optional)</span>'}</label>${hint ? `<p class="hint" id="${id}-hint">${esc(hint)}</p>` : ""}${control}</div>`;
}

// A form posts through app.js. data-form names the handler; data-* carry ids.
export function form(name, inner, { submit = "Save", data = {}, danger = false, cancel = "" } = {}) {
  const attrs = Object.entries(data).map(([k, v]) => ` data-${esc(k)}="${esc(v)}"`).join("");
  return `<form data-form="${esc(name)}"${attrs} novalidate>${inner}<div class="form-actions"><button type="submit" class="btn ${danger ? "btn-danger" : "btn-primary"}">${esc(submit)}</button>${cancel}</div></form>`;
}

export function section(title, body, { id = "" } = {}) {
  return `<section class="panel"${id ? ` id="${esc(id)}"` : ""}><h2>${esc(title)}</h2>${body}</section>`;
}
