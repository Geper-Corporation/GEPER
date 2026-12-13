// Small HTML building blocks. Pure functions returning strings.
import { esc } from "./util.js";

export function page(title, body, { lede = "", actions = "" } = {}) {
  return `<header class="page-head">
      <div><h1 id="page-title" tabindex="-1">${esc(title)}</h1>${lede ? `<p class="lede">${esc(lede)}</p>` : ""}</div>
      ${actions ? `<div class="page-actions">${actions}</div>` : ""}
    </header>
    ${body}`;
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

// cols: [{key, label, render?(row) -> html}]
export function table(cols, rows, { caption = "", emptyText = "Nothing to show." } = {}) {
  if (!rows || rows.length === 0) return empty(emptyText);
  const head = cols.map((c) => `<th scope="col">${esc(c.label)}</th>`).join("");
  const body = rows.map((r) => `<tr>${cols.map((c) => `<td>${c.render ? c.render(r) : esc(r[c.key])}</td>`).join("")}</tr>`).join("");
  return `<div class="table-wrap"><table>${caption ? `<caption class="visually-hidden">${esc(caption)}</caption>` : ""}<thead><tr>${head}</tr></thead><tbody>${body}</tbody></table></div>`;
}

export function dl(pairs) {
  const items = pairs.filter(Boolean).map(([k, v]) => `<div><dt>${esc(k)}</dt><dd>${v}</dd></div>`).join("");
  return `<dl class="facts">${items}</dl>`;
}

export function field(name, labelText, opts = {}) {
  const { type = "text", value = "", required = false, hint = "", options = null, rows = 6, autocomplete = "", maxlength = "", inputmode = "" } = opts;
  const id = `f-${name}`;
  const desc = hint ? ` aria-describedby="${id}-hint"` : "";
  const req = required ? " required" : "";
  let control;
  if (options) {
    control = `<select id="${id}" name="${esc(name)}"${req}${desc}>${options
      .map(([v, l]) => `<option value="${esc(v)}"${String(v) === String(value) ? " selected" : ""}>${esc(l)}</option>`)
      .join("")}</select>`;
  } else if (type === "textarea") {
    control = `<textarea id="${id}" name="${esc(name)}" rows="${rows}"${req}${desc}${maxlength ? ` maxlength="${esc(maxlength)}"` : ""}>${esc(value)}</textarea>`;
  } else {
    control = `<input id="${id}" name="${esc(name)}" type="${esc(type)}" value="${esc(value)}"${req}${desc}${autocomplete ? ` autocomplete="${esc(autocomplete)}"` : ""}${maxlength ? ` maxlength="${esc(maxlength)}"` : ""}${inputmode ? ` inputmode="${esc(inputmode)}"` : ""}>`;
  }
  return `<div class="field"><label for="${id}">${esc(labelText)}</label>${hint ? `<p class="hint" id="${id}-hint">${esc(hint)}</p>` : ""}${control}</div>`;
}

// A form posts through app.js. data-form names the handler; data-* carry ids.
export function form(name, inner, { submit = "Save", data = {}, extra = "", className = "" } = {}) {
  const attrs = Object.entries(data).map(([k, v]) => ` data-${esc(k)}="${esc(v)}"`).join("");
  return `<form data-form="${esc(name)}"${attrs}${className ? ` class="${esc(className)}"` : ""} novalidate>${inner}<div class="form-actions"><button type="submit" class="btn btn-primary">${esc(submit)}</button>${extra}</div></form>`;
}

export function section(title, body) {
  return `<section class="panel"><h2>${esc(title)}</h2>${body}</section>`;
}
