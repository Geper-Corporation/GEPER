// Toasts, dialogs, menus, copying and formatting, shared by the shell and features.
import { append, button, clear, h, icon, iconButton } from './dom.js';

// ---------- toasts ----------
export function toast(message, { type = 'info', action, timeout } = {}) {
  const host = document.getElementById('toasts');
  const close = () => el.remove();
  const el = h('div', { class: 'toast', dataset: { type } },
    h('p', null, message),
    action ? button(action.label, { size: 'sm', onClick: () => { close(); action.run(); } }) : null,
    iconButton('x', 'Dismiss', { size: 'sm', onClick: close }));
  host.append(el);
  while (host.children.length > 4) host.firstElementChild.remove();
  const wait = timeout ?? (type === 'error' ? 9000 : 4500);
  if (wait) setTimeout(close, wait);
  return close;
}

// ---------- dialogs ----------
// actions: [{ label, variant, submit, run(close) -> Promise|any, align: 'start' }]
export function dialog({ title, description, body, actions = [], size, onClose, initialFocus } = {}) {
  const el = h('dialog', { class: 'dialog', dataset: size ? { size } : undefined, 'aria-label': title });
  const footer = h('div', { class: 'dialog-foot' });
  const form = h('form', { method: 'dialog', novalidate: true });
  let closed = false;
  const close = (value) => {
    if (closed) return;
    closed = true;
    el.close();
    el.remove();
    onClose?.(value);
  };
  for (const action of actions) {
    const btn = button(action.label, {
      variant: action.variant, iconName: action.icon, type: action.submit ? 'submit' : 'button',
      class: action.align === 'start' ? 'btn spacer' : undefined,
    });
    if (action.variant) btn.classList.add(`btn-${action.variant}`);
    if (action.align === 'start') btn.classList.add('spacer');
    if (!action.submit) btn.addEventListener('click', () => runAction(action, btn, close));
    action.button = btn;
    footer.append(btn);
  }
  form.addEventListener('submit', (event) => {
    event.preventDefault();
    const submit = actions.find((a) => a.submit);
    if (submit) runAction(submit, submit.button, close);
  });
  append(form, [
    h('div', { class: 'dialog-head' },
      h('div', null, h('h2', null, title), description ? h('p', null, description) : null),
      iconButton('x', 'Close', { onClick: () => close() })),
    h('div', { class: 'dialog-body' }, body),
    actions.length ? footer : null]);
  el.append(form);
  el.addEventListener('cancel', (event) => { event.preventDefault(); close(); });
  el.addEventListener('click', (event) => { if (event.target === el) close(); });
  document.body.append(el);
  el.showModal();
  (initialFocus || el.querySelector('input, select, textarea'))?.focus();
  return { el, close };
}

async function runAction(action, btn, close) {
  if (!action.run) return close();
  btn.setAttribute('aria-busy', 'true');
  btn.disabled = true;
  try {
    const result = await action.run(close);
    if (result !== false) close(result);
  } catch (error) {
    console.error(error);
  } finally {
    btn.removeAttribute('aria-busy');
    btn.disabled = false;
  }
}

export function confirmDialog({ title, message, confirmLabel = 'Confirm', danger = false }) {
  return new Promise((resolve) => {
    dialog({
      title, body: h('p', { class: 'muted small', style: { margin: 0 } }, message),
      onClose: (value) => resolve(value === true),
      actions: [
        { label: 'Cancel', variant: 'ghost', run: (close) => { close(false); return false; } },
        { label: confirmLabel, variant: danger ? 'danger' : 'primary', submit: true, run: (close) => { close(true); return false; } },
      ],
    });
  });
}

// ---------- menus ----------
let openMenu = null;
export function menu(anchor, items) {
  closeMenu();
  const el = h('div', { class: 'menu', role: 'menu' }, items.map((item) => h('button', {
    type: 'button', role: 'menuitem', class: item.danger ? 'danger' : '',
    onClick: () => { closeMenu(); item.run(); },
  }, item.icon ? icon(item.icon, 16) : null, item.label)));
  document.body.append(el);
  const rect = anchor.getBoundingClientRect();
  const width = el.offsetWidth;
  el.style.left = `${Math.max(8, Math.min(rect.right - width, window.innerWidth - width - 8))}px`;
  const below = rect.bottom + 4;
  el.style.top = `${below + el.offsetHeight > window.innerHeight ? rect.top - el.offsetHeight - 4 : below}px`;
  el.querySelector('button')?.focus();
  const onKey = (e) => { if (e.key === 'Escape') { closeMenu(); anchor.focus(); } };
  const onDown = (e) => { if (!el.contains(e.target)) closeMenu(); };
  setTimeout(() => {
    document.addEventListener('mousedown', onDown);
    document.addEventListener('keydown', onKey);
  });
  openMenu = () => {
    el.remove();
    document.removeEventListener('mousedown', onDown);
    document.removeEventListener('keydown', onKey);
  };
}
export function closeMenu() {
  if (openMenu) { openMenu(); openMenu = null; }
}

// ---------- copying ----------
export async function copyText(text) {
  try {
    await navigator.clipboard.writeText(text);
  } catch {
    const area = h('textarea', { style: { position: 'fixed', opacity: '0' } });
    area.value = text;
    document.body.append(area);
    area.select();
    document.execCommand('copy');
    area.remove();
  }
  toast('Copied.', { type: 'success', timeout: 1800 });
}

// ---------- formatting ----------
export const format = {
  number: (n) => new Intl.NumberFormat().format(n ?? 0),
  shortId: (id, size = 8) => (id ? String(id).slice(0, size) : ''),
  time: (seconds) => new Date(seconds * 1000).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' }),
  dateTime: (seconds) => new Date(seconds * 1000).toLocaleString([], { dateStyle: 'medium', timeStyle: 'short' }),
  day(seconds) {
    const date = new Date(seconds * 1000);
    const today = new Date();
    const start = new Date(today.getFullYear(), today.getMonth(), today.getDate()).getTime();
    if (date.getTime() >= start) return 'Today';
    if (date.getTime() >= start - 86400000) return 'Yesterday';
    return 'Earlier';
  },
  plural: (n, one, many = `${one}s`) => `${format.number(n)} ${n === 1 ? one : many}`,
};

// An id shown in monospace with a copy button.
export function idPill(id, { size = 8, label } = {}) {
  return h('span', { class: 'id-pill', title: id },
    label ? h('span', { class: 'muted' }, label) : null,
    h('span', null, size ? format.shortId(id, size) : id),
    iconButton('copy', 'Copy id', { size: 'sm', onClick: () => copyText(id) }));
}

export function setBusy(btn, busy) {
  if (busy) { btn.setAttribute('aria-busy', 'true'); btn.disabled = true; }
  else { btn.removeAttribute('aria-busy'); btn.disabled = false; }
}

export { clear };
