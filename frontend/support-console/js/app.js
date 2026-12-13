// GEPER support console: DOM mount, hash router, data loading and form handling.
// What to show is decided in views.js; this file only fetches, mounts HTML and turns
// form submits and button presses into API calls.
import { createClient, ApiError, signInMessage, LOGIN_PATH, ME_PATH, LOGOUT_PATH } from "./api.js";
import { esc } from "./util.js";
import { notice } from "./ui.js";
import * as views from "./views.js";

const state = { me: null, flash: null, returnTo: null, hospitals: new Map(), assignees: null };
const api = createClient({ onUnauthorised: () => toSignIn() });

const $main = () => document.getElementById("main");
const $nav = () => document.getElementById("nav");

function mount(html) {
  const el = $main();
  el.innerHTML = (state.flash ? notice(state.flash.text, state.flash.tone) : "") + html;
  state.flash = null;
  const h = el.querySelector("h1");
  if (h) { h.setAttribute("tabindex", "-1"); h.focus({ preventScroll: false }); }
  document.title = `${h ? h.textContent : "GEPER"} | GEPER Support`;
}

function flash(text, tone = "ok") { state.flash = { text, tone }; }

function route() {
  const raw = location.hash.replace(/^#/, "") || "/";
  const [path, query = ""] = raw.split("?");
  return { parts: path.split("/").filter(Boolean).map(decodeURIComponent), query: Object.fromEntries(new URLSearchParams(query)) };
}

function go(hash) {
  if (location.hash === hash) render();
  else location.hash = hash;
}

function toSignIn() {
  state.me = null;
  const r = location.hash;
  if (r && !r.startsWith("#/signin")) state.returnTo = r;
  renderNav();
  go("#/signin");
}

function msg(e) { return e instanceof ApiError ? e.message : "Something went wrong. Try again."; }

function values(formEl) {
  const out = {};
  for (const [k, v] of new FormData(formEl)) out[k] = typeof v === "string" ? v.trim() : v;
  return out;
}

function renderNav() {
  const nav = $nav();
  if (!state.me) { nav.innerHTML = ""; nav.hidden = true; return; }
  nav.hidden = false;
  const current = route().parts[0] || "";
  nav.innerHTML = `<ul><li><a href="#/"${current === "" || current === "tickets" ? ' aria-current="page"' : ""}>Tickets</a></li></ul>` +
    `<ul><li class="who">${esc(state.me.display_name || state.me.email)}</li><li><button type="button" class="link-button" data-action="sign-out">Sign out</button></li></ul>`;
}

async function loadMe() {
  try {
    state.me = await api.get(ME_PATH);
    return true;
  } catch (e) {
    if (e instanceof ApiError && e.status === 401) { state.me = null; return false; }
    throw e;
  }
}

async function assignees() {
  if (state.assignees) return state.assignees;
  try {
    const r = await api.get("/platform/support/assignees");
    state.assignees = r && Array.isArray(r.assignees) ? r.assignees : [];
  } catch (e) {
    if (e instanceof ApiError && e.status === 401) throw e;
    return [];
  }
  return state.assignees;
}

// ---------- Screens ----------

const screens = {
  async signin() { mount(views.signInHtml()); },

  async queue(_parts, query) {
    let data;
    try {
      data = await api.get("/platform/support/tickets" + views.queueQuery(query, state.me.operator_id));
    } catch (e) {
      if (e instanceof ApiError && e.status === 401) throw e;
      data = { tickets: [], error: msg(e) };
    }
    for (const t of (data && data.tickets) || []) if (t.org_id) state.hospitals.set(t.org_id, t.organisation_name || t.org_id);
    mount(views.queueHtml(state.me, data, query, { hospitals: [...state.hospitals.entries()] }));
  },

  async tickets(parts) {
    if (!parts[1]) return go("#/");
    const id = encodeURIComponent(parts[1]);
    const [ticket, list] = await Promise.all([api.get(`/platform/support/tickets/${id}`), assignees()]);
    mount(views.ticketHtml(state.me, ticket, { assignees: list }));
  },
};

async function render() {
  const { parts, query } = route();
  const name = parts[0] || "queue";
  try {
    if (name === "signin") {
      if (state.me || (await loadMe())) { renderNav(); return go("#/"); }
      renderNav();
      return screens.signin();
    }
    if (!state.me && !(await loadMe())) return toSignIn();
    renderNav();
    const screen = screens[name];
    if (!screen) return mount(views.notFoundHtml());
    await screen(parts, query);
  } catch (e) {
    if (e instanceof ApiError && e.status === 401) return;
    if (e instanceof ApiError && e.status === 404) return mount(views.notFoundHtml(e.message));
    mount(views.errorHtml(msg(e)));
  }
}

// ---------- Forms ----------

const handlers = {
  async signin(v) {
    if (!v.email || !v.password || !v.totp_code) {
      return mount(views.signInHtml({ email: v.email, error: "Enter your email, password and authenticator code." }));
    }
    try {
      await api.post(LOGIN_PATH, { email: v.email, password: v.password, totp_code: v.totp_code });
    } catch (e) {
      return mount(views.signInHtml({ email: v.email, error: signInMessage(e) }));
    }
    state.me = null; state.assignees = null;
    if (!(await loadMe())) return mount(views.signInHtml({ email: v.email, error: signInMessage(new ApiError(401)) }));
    renderNav();
    const back = state.returnTo; state.returnTo = null;
    go(back || "#/");
  },
  "queue-filter"(v) {
    const q = new URLSearchParams();
    for (const k of ["status", "org_id", "assigned"]) if (v[k]) q.set(k, v[k]);
    const s = q.toString();
    go("#/" + (s ? `?${s}` : ""));
  },
  async reply(v, d) {
    if (!v.body) throw new ApiError(422, "invalid_support_reply", "Write a reply before you send it.");
    await api.post(`/platform/support/tickets/${encodeURIComponent(d.id)}/replies`, { body: v.body });
    flash("Reply sent to the hospital administrator.");
    render();
  },
  async assign(v, d) {
    await api.post(`/platform/support/tickets/${encodeURIComponent(d.id)}/assignment`, { assignee_id: v.assignee_id || null });
    flash(v.assignee_id ? "Ticket assigned." : "Ticket unassigned.");
    render();
  },
  async status(v, d) {
    await api.post(`/platform/support/tickets/${encodeURIComponent(d.id)}/status`, { status: v.status });
    flash("Status changed.");
    render();
  },
};

const actions = {
  async "sign-out"() {
    try { await api.post(LOGOUT_PATH); } catch { /* the session may already be gone */ }
    state.me = null; state.assignees = null; state.hospitals = new Map();
    renderNav();
    flash("You are signed out.", "info");
    go("#/signin");
  },
  async "assign-me"(d) {
    await api.post(`/platform/support/tickets/${encodeURIComponent(d.id)}/assignment`, { assignee_id: state.me.operator_id });
    flash("Ticket assigned to you.");
    render();
  },
  async unassign(d) {
    await api.post(`/platform/support/tickets/${encodeURIComponent(d.id)}/assignment`, { assignee_id: null });
    flash("Ticket unassigned.");
    render();
  },
};

function showError(target, e) {
  const html = notice(msg(e), "danger").replace('<p class="', '<p class="form-error ');
  const box = target.querySelector(".form-error");
  if (box) box.outerHTML = html;
  else target.insertAdjacentHTML("afterbegin", html);
}

function busy(el, on) {
  if (el.tagName === "BUTTON") { el.disabled = on; return; }
  for (const b of el.querySelectorAll("button")) b.disabled = on;
}

document.addEventListener("submit", async (ev) => {
  const f = ev.target.closest("form[data-form]");
  if (!f) return;
  ev.preventDefault();
  const h = handlers[f.dataset.form];
  if (!h) return;
  busy(f, true);
  try { await h(values(f), { ...f.dataset }, f); }
  catch (e) { if (!(e instanceof ApiError && e.status === 401)) showError(f, e); }
  finally { if (document.body.contains(f)) busy(f, false); }
});

document.addEventListener("click", async (ev) => {
  const b = ev.target.closest("[data-action]");
  if (!b) return;
  const a = actions[b.dataset.action];
  if (!a) return;
  ev.preventDefault();
  busy(b, true);
  try { await a({ ...b.dataset }); }
  catch (e) { if (!(e instanceof ApiError && e.status === 401)) showError($main(), e); }
  finally { if (document.body.contains(b)) busy(b, false); }
});

window.addEventListener("hashchange", render);
render();
