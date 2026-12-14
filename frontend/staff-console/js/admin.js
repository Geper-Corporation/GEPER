// Administration and GEPER support screens. Administrator only; the server checks every call again.
// Pure ...Html() functions build the screens; register(ctx) wires loaders, forms and buttons into app.js.
// One-time secrets (activation tokens, set-up and recovery codes) are rendered once and never kept in state.
import { esc, fmtDateTime, qs } from "./util.js";
import { page, section, table, dl, field, form, notice, badge, empty, pager, link } from "./ui.js";
import { roleLabel } from "./access.js";

// ---------- Labels ----------

export const ROLES = Object.freeze(["Orderer", "Lab technician", "Interpreter", "Approver", "Administrator", "Auditor", "Legal and Privacy"]);
export const STEP_UP_ROLES = Object.freeze(["Approver", "Administrator"]);

export function needsStepUp(role) {
  return STEP_UP_ROLES.includes(String(role || ""));
}

export const STAFF_STATE_LABELS = Object.freeze({
  invited: "Invited",
  invitation_expired: "Invitation expired",
  active: "Active",
  mfa_pending: "Authenticator not set up",
  locked: "Locked",
  deactivated: "Disabled",
});

export const INVITATION_STATUS_LABELS = Object.freeze({ pending: "Waiting", expired: "Expired", accepted: "Accepted", revoked: "Revoked" });

export const SUPPORT_CATEGORY_LABELS = Object.freeze({
  sign_in_or_access: "Sign-in or access",
  reports: "Reports",
  lab_or_samples: "Lab or samples",
  analysis: "Analysis",
  integration: "Connections to other systems",
  performance: "Speed or performance",
  other: "Something else",
});

export const SUPPORT_PRIORITY_LABELS = Object.freeze({ low: "Low", normal: "Normal", high: "High", urgent: "Urgent" });

export const SUPPORT_STATUS_LABELS = Object.freeze({
  open: "Open",
  in_progress: "In progress",
  waiting_on_hospital: "Waiting on you",
  resolved: "Resolved",
  closed: "Closed",
});

const SYSTEM_STATE_LABELS = Object.freeze({
  ok: "Checked",
  not_configured: "Offline updates are not set up here",
  not_checked_yet: "Not checked yet",
  unreadable: "The update status could not be read",
});

export function labelFor(map, value) {
  if (value === null || value === undefined || value === "") return "Not recorded";
  if (Object.prototype.hasOwnProperty.call(map, value)) return map[value];
  const s = String(value).replace(/_/g, " ");
  return s.charAt(0).toUpperCase() + s.slice(1);
}

const STATE_TONES = { active: "ok", invited: "neutral", mfa_pending: "warn", locked: "warn", invitation_expired: "muted", deactivated: "danger" };
const TICKET_TONES = { open: "neutral", in_progress: "neutral", waiting_on_hospital: "warn", resolved: "ok", closed: "muted" };

// Server codes whose generic message would be unclear on these screens.
export const CODES = Object.freeze({
  invalid_network_range: "That is not a valid network range. Enter an address with a prefix, for example 10.20.0.0/16 or 192.168.1.0/24.",
  invalid_network_label: "Give the range a short name, for example Main hospital or Pathology block.",
  network_range_exists: "That network range is already on the list.",
  network_range_lockout: "The first range you add must include the address you are using now. Otherwise this console would stop working for you as soon as it is saved. Add the range your computer is on first.",
  step_up_required: "Enter a fresh code from your authenticator app to confirm this change.",
  invalid_support_subject: "Give the request a subject of 1 to 200 characters.",
  invalid_support_description: "Describe the problem in 1 to 10,000 characters.",
  invalid_support_reply: "Write a reply before you send it.",
  invalid_support_category: "Choose a category.",
  invalid_support_priority: "Choose a priority.",
  invalid_attachment: "The attachment could not be read. Attach it again.",
  attachment_too_large: "The attachment is too large.",
  attachment_type_refused: "Attach a PNG or JPEG picture, or a plain text file.",
  support_ticket_not_open: "This request is no longer open, so it can't take a reply.",
  support_ticket_already_closed: "This request is already closed.",
  support_ticket_not_reopenable: "This request can't be reopened.",
  support_reopen_window_passed: "The time to reopen this request has passed. Open a new request instead.",
});

// ---------- Small pieces ----------

// A field with its own id, for forms repeated on one page (one per row).
function rowField(id, name, labelText, { type = "text", hint = "", required = false, inputmode = "", autocomplete = "" } = {}) {
  const hid = hint ? ` aria-describedby="${esc(id)}-hint"` : "";
  return `<div class="field"><label for="${esc(id)}">${esc(labelText)}${required ? "" : ' <span class="optional">(optional)</span>'}</label>${hint ? `<p class="hint" id="${esc(id)}-hint">${esc(hint)}</p>` : ""}<input id="${esc(id)}" name="${esc(name)}" type="${esc(type)}"${required ? " required" : ""}${hid}${inputmode ? ` inputmode="${esc(inputmode)}"` : ""}${autocomplete ? ` autocomplete="${esc(autocomplete)}"` : ""}></div>`;
}

export const STEP_UP_HINT = "Granting Approver or Administrator needs a fresh 6-digit code from your own authenticator app.";

function codeField(id, { hint = "A fresh 6-digit code from your own authenticator app.", required = false } = {}) {
  return rowField(id, "totp_code", "Authenticator code", { hint, required, inputmode: "numeric", autocomplete: "one-time-code" });
}

function cleanCode(v) {
  return String(v || "").replace(/\s+/g, "");
}

function hoursField(id) {
  return rowField(id, "expires_in_hours", "Expires after (hours)", { type: "number", inputmode: "numeric", hint: "1 to 336 hours (14 days). Leave empty for the usual time." });
}

export function parseHours(v) {
  if (v === undefined || v === null || v === "") return undefined;
  const n = Number(v);
  if (!Number.isFinite(n) || n < 1 || n > 336) return NaN;
  return n;
}

function backLink(href, text) {
  return `<p>${link(href, text)}</p>`;
}

function errorNotice(data) {
  return data && data.error ? notice(data.error, "danger") : "";
}

// ---------- Landing ----------

export const ADMIN_AREAS = Object.freeze([
  ["#/admin/staff", "Staff directory", "Find staff, see their roles and open their accounts."],
  ["#/admin/invitations", "Invitations", "Invite new staff and manage invitations that are waiting."],
  ["#/admin/network", "Hospital network", "Choose which networks the console can be used from."],
  ["#/admin/patient-logins", "Patient portal logins", "Set up or manage a patient's portal login."],
  ["#/admin/tests", "Tests catalogue", "Add tests that can be ordered, or retire them."],
  ["#/admin/organisation", "Organisation", "The hospital's registered details."],
  ["#/admin/system", "System updates", "The installed version and any updates waiting."],
  ["#/admin/activity", "Activity", "Recent administration actions."],
  ["#/support", "GEPER Labs support", "Ask GEPER Labs for help and follow your requests."],
]);

export function adminHomeHtml() {
  const items = ADMIN_AREAS.map(([href, title, text]) => `<li><a href="${esc(href)}">${esc(title)}</a><p class="hint">${esc(text)}</p></li>`).join("");
  return page("Administration", `<ul class="results">${items}</ul>`, { lede: "Manage staff, access and the hospital's settings." });
}

// ---------- Staff directory ----------

export function staffDirectoryHtml(data, query = {}) {
  const roleOptions = [["", "Any role"], ...ROLES.map((r) => [r, roleLabel(r)])];
  const stateOptions = [["", "Any state"], ...Object.entries(STAFF_STATE_LABELS)];
  const filter = `<form data-form="admin-staff-filter" class="inline-form" novalidate>${field("q", "Search name or email", { value: query.q || "" })}${field("state", "State", { options: stateOptions, value: query.state || "" })}${field("role", "Role", { options: roleOptions, value: query.role || "" })}<div class="form-actions"><button class="btn" type="submit">Search</button></div></form>`;
  const rows = (data && data.items) || [];
  const list = table([
    { label: "Name", render: (r) => r.kind === "user" ? `<a href="#/admin/users/${encodeURIComponent(String(r.id))}">${esc(r.full_name || r.email)}</a>` : `${esc(r.full_name || r.email)} <span class="hint">(invitation)</span>` },
    { label: "Email", render: (r) => esc(r.email) },
    { label: "Roles", render: (r) => esc((r.roles || []).map(roleLabel).join(", ") || "None") },
    { label: "State", render: (r) => badge(labelFor(STAFF_STATE_LABELS, r.state), STATE_TONES[r.state] || "neutral") + (r.password_reset_pending ? ` <span class="hint">Password reset sent</span>` : "") },
    { label: "Added", render: (r) => esc(fmtDateTime(r.created_at)) },
  ], rows, { emptyText: "No staff match this search." });
  const more = pager(data || {}, (offset) => "#/admin/staff" + qs({ q: query.q, state: query.state, role: query.role, offset }));
  const actions = `<a class="btn" href="#/admin/invitations/new">Invite staff</a>`;
  return page("Staff directory", errorNotice(data) + filter + list + more + backLink("#/admin", "Back to administration"), { actions });
}

// ---------- User detail ----------

export function roleGrantFormHtml(userId) {
  return form("admin-role-add",
    field("role", "Role", { options: ROLES.map((r) => [r, roleLabel(r)]), required: true }) +
    field("basis", "Qualification basis", { type: "textarea", hint: "Needed for Approver: the qualification that allows this person to sign reports." }) +
    codeField("f-role-add-code", { hint: STEP_UP_HINT }),
    { submit: "Add role", data: { id: userId } });
}

function roleRemoveForm(userId, role, i) {
  const code = needsStepUp(role) ? codeField(`role-rm-code-${i}`, { hint: "Removing this role needs a fresh code from your own authenticator app." }) : "";
  return `<form data-form="admin-role-remove" data-id="${esc(userId)}" data-role="${esc(role)}" class="inline-form" novalidate>${code}<div class="form-actions"><button type="submit" class="btn btn-small btn-danger">Remove role</button></div></form>`;
}

export function userDetailHtml(user) {
  const u = user || {};
  const id = u.user_id;
  const roleRows = u.roles || [];
  const facts = dl([
    ["Email", esc(u.email)],
    ["Name", esc(u.full_name || "Not recorded")],
    ["Registration number", esc(u.registration_number || "Not recorded")],
    ["Hospital", esc(u.hospital || "Not recorded")],
    ["Account", u.disabled ? badge("Disabled", "danger") : badge("Active", "ok")],
    ["Authenticator", u.mfa_enrolled ? esc("Set up") : badge("Not set up", "warn")],
    u.locked_until ? ["Locked until", esc(fmtDateTime(u.locked_until))] : null,
    ["Password last changed", esc(fmtDateTime(u.password_changed_at))],
    ["Added", esc(fmtDateTime(u.created_at))],
  ]);

  const roles = section("Roles", table([
    { label: "Role", render: (r) => esc(roleLabel(r.role)) },
    { label: "Basis", render: (r) => esc(r.basis || "") },
    { label: "Given", render: (r) => esc(fmtDateTime(r.assigned_at)) },
    { label: "Remove", render: (r) => roleRemoveForm(id, r.role, roleRows.indexOf(r)) },
  ], roleRows, { emptyText: "No roles yet." }) + `<h3>Add a role</h3>` + roleGrantFormHtml(id));

  const identity = section("Identity", `<p class="hint">These print on reports this person signs.</p>` + form("admin-identity",
    field("full_name", "Full name", { value: u.full_name || "", required: true, maxlength: 200 }) +
    field("registration_number", "Registration number", { value: u.registration_number || "", required: true, maxlength: 200 }) +
    field("hospital", "Hospital", { value: u.hospital || "", required: true, maxlength: 200 }),
    { submit: "Save identity", data: { id } }));

  const toggle = u.disabled
    ? `<button type="button" class="btn" data-action="admin-user-disabled" data-id="${esc(id)}" data-disabled="false">Enable account</button>`
    : `<button type="button" class="btn btn-danger" data-action="admin-user-disabled" data-id="${esc(id)}" data-disabled="true">Disable account</button>`;
  const unlock = u.locked_until ? ` <button type="button" class="btn" data-action="admin-user-unlock" data-id="${esc(id)}">Unlock account</button>` : "";
  const account = section("Account", `<p>${toggle}${unlock}</p>` +
    `<h3>Password reset</h3><p class="hint">Makes a one-time activation token this person uses to choose a new password.</p>` +
    form("admin-password-reset", hoursField("pr-hours") + codeField("pr-code"), { submit: "Make password reset invitation", data: { id } }));

  const mfa = section("Authenticator app",
    `<p>A set-up code lets this person set up their authenticator app at sign-in.</p><p><button type="button" class="btn" data-action="admin-mfa-code" data-id="${esc(id)}">Make set-up code</button></p>` +
    `<h3>Recovery when the phone is lost</h3><p class="hint">One administrator records the request after checking who the person is. A different administrator then approves it and gets the recovery code. You can't approve a request you made yourself.</p>` +
    form("admin-mfa-recovery-request",
      rowField("rq-method", "method", "How you checked their identity", { hint: "For example, in person with hospital ID." }) +
      rowField("rq-reference", "reference", "Reference") +
      rowField("rq-verified", "verified_by", "Checked by") +
      codeField("rq-code"),
      { submit: "Record recovery request", data: { id } }) +
    `<h3>Approve a recovery request</h3><p class="hint">Only an administrator other than the one who recorded the request can approve it.</p>` +
    form("admin-mfa-recovery-approve",
      rowField("ap-method", "method", "How you checked their identity") +
      rowField("ap-reference", "reference", "Reference") +
      rowField("ap-verified", "verified_by", "Checked by") +
      codeField("ap-code"),
      { submit: "Approve and make recovery code", data: { id } }));

  return page(u.full_name || u.email || "Staff member", facts + roles + identity + account + mfa + backLink("#/admin/staff", "Back to the staff directory"));
}

// ---------- One-time secret ----------

export const SHOWN_ONCE = "This is shown only once and won't be shown again. Copy it now and pass it on securely.";

export function secretOnceHtml({ title, lede = "", secretLabel = "Code", secret = "", facts = [], back = "#/admin", backText = "Done" } = {}) {
  const body = (facts.length ? dl(facts.map(([k, v]) => [k, esc(v)])) : "") +
    section(secretLabel,
      `<p><code id="admin-one-time" class="secret wrap">${esc(secret)}</code></p>` +
      `<p><button type="button" class="btn" data-action="admin-copy" data-target="admin-one-time">Copy</button></p>` +
      notice(SHOWN_ONCE, "warn")) +
    `<p><a class="btn btn-primary" href="${esc(back)}">${esc(backText)}</a></p>`;
  return page(title || "One-time code", body, { lede });
}

export function invitationIssuedHtml(inv, { back = "#/admin/invitations" } = {}) {
  const i = inv || {};
  return secretOnceHtml({
    title: i.purpose === "password_reset" ? "Password reset invitation made" : "Invitation made",
    lede: "Give this activation token to the person. They use it to set their password.",
    secretLabel: "Activation token",
    secret: i.activation_token,
    facts: [["Email", i.email], ["Roles", (i.roles || []).map(roleLabel).join(", ") || "None"], ["Expires", fmtDateTime(i.expires_at)]],
    back,
  });
}

export function enrolmentCodeHtml(issued, { recovery = false, userId = "" } = {}) {
  const c = issued || {};
  return secretOnceHtml({
    title: recovery ? "Recovery code made" : "Set-up code made",
    lede: "Give this code to the person. They enter it at sign-in to set up their authenticator app.",
    secretLabel: recovery ? "Recovery code" : "Set-up code",
    secret: c.code,
    facts: [["Expires", fmtDateTime(c.expires_at)]],
    back: userId ? `#/admin/users/${encodeURIComponent(userId)}` : "#/admin/staff",
    backText: "Back to the account",
  });
}

// ---------- Invitations ----------

export function invitationsHtml(data, query = {}) {
  const statusOptions = [["", "Any status"], ...Object.entries(INVITATION_STATUS_LABELS)];
  const filter = `<form data-form="admin-invitation-filter" class="inline-form" novalidate>${field("status", "Status", { options: statusOptions, value: query.status || "" })}<div class="form-actions"><button class="btn" type="submit">Show</button></div></form>`;
  const rows = (data && data.items) || [];
  const list = table([
    { label: "Email", render: (r) => esc(r.email) },
    { label: "For", render: (r) => esc(r.purpose === "password_reset" ? "Password reset" : "New account") },
    { label: "Roles", render: (r) => esc((r.roles || []).map(roleLabel).join(", ") || "None") },
    { label: "Status", render: (r) => badge(labelFor(INVITATION_STATUS_LABELS, r.status), r.status === "pending" ? "neutral" : r.status === "accepted" ? "ok" : "muted") },
    { label: "Expires", render: (r) => esc(fmtDateTime(r.expires_at)) },
    { label: "Actions", render: (r) => ["pending", "expired"].includes(r.status)
      ? `<a class="btn btn-small" href="#/admin/invitations/${encodeURIComponent(String(r.invitation_id))}/resend">Resend</a>${r.status === "pending" ? ` <button type="button" class="btn btn-small btn-danger" data-action="admin-invitation-revoke" data-id="${esc(r.invitation_id)}">Revoke</button>` : ""}`
      : "" },
  ], rows, { emptyText: "No invitations." });
  const more = pager(data || {}, (offset) => "#/admin/invitations" + qs({ status: query.status, offset }));
  return page("Invitations", errorNotice(data) + filter + list + more + backLink("#/admin", "Back to administration"), { actions: `<a class="btn btn-primary" href="#/admin/invitations/new">Invite staff</a>` });
}

export function invitationNewHtml({ values = {} } = {}) {
  const chosen = new Set(values.roles || []);
  const boxes = ROLES.map((r, i) => `<div class="choice"><input type="checkbox" id="inv-role-${i}" name="role:${esc(r)}" value="on"${chosen.has(r) ? " checked" : ""}><label for="inv-role-${i}">${esc(roleLabel(r))}</label></div>`).join("");
  return page("Invite staff", form("admin-invitation-new",
    field("email", "Email", { type: "email", required: true, value: values.email || "", autocomplete: "off", maxlength: 320 }) +
    `<fieldset><legend>Roles</legend>${boxes}</fieldset>` +
    field("approver_basis", "Approver qualification basis", { type: "textarea", maxlength: 500, hint: "Needed when you invite an Approver." }) +
    hoursField("inv-hours") +
    codeField("inv-code", { hint: STEP_UP_HINT }),
    { submit: "Send invitation" }) + backLink("#/admin/invitations", "Back to invitations"), { lede: "The person gets an activation token to set their password and then sets up their authenticator app." });
}

export function invitationResendHtml(inv, id) {
  const i = inv || {};
  const facts = inv ? dl([["Email", esc(i.email)], ["Roles", esc((i.roles || []).map(roleLabel).join(", ") || "None")], ["Status", esc(labelFor(INVITATION_STATUS_LABELS, i.status))]]) : "";
  return page("Resend invitation", facts + `<p>Resending makes a new activation token. The old one stops working.</p>` + form("admin-invitation-resend",
    hoursField("rs-hours") + codeField("rs-code", { hint: STEP_UP_HINT }),
    { submit: "Resend invitation", data: { id } }) + backLink("#/admin/invitations", "Back to invitations"));
}

export function rolesFromValues(v) {
  return Object.keys(v || {}).filter((k) => k.startsWith("role:") && v[k]).map((k) => k.slice(5)).filter((r) => ROLES.includes(r));
}

// ---------- Patient portal logins ----------

export function patientLoginsHtml({ created = null } = {}) {
  const made = created ? notice(`Portal login made. Its login id is ${created}. Keep it to manage the login later.`, "ok") : "";
  const create = section("Set up a portal login", form("admin-patient-login-new",
    field("patient_id", "Patient id", { required: true, hint: "Shown on the patient's page." }) +
    field("email", "Patient's email", { type: "email", required: true, autocomplete: "off" }) +
    field("password", "Temporary password", { type: "password", required: true, autocomplete: "new-password", hint: "Give it to the patient in person. They change it when they first sign in." }),
    { submit: "Set up portal login" }));
  const manage = section("Manage an existing login",
    form("admin-patient-login-disabled",
      rowField("pl-id-1", "login_id", "Portal login id", { required: true }) +
      `<div class="field"><label for="pl-dis">Change</label><select id="pl-dis" name="disabled"><option value="true">Disable login</option><option value="false">Enable login</option></select></div>`,
      { submit: "Save change" }) +
    form("admin-patient-login-unlock", rowField("pl-id-2", "login_id", "Portal login id", { required: true }), { submit: "Unlock login" }) +
    form("admin-patient-login-password",
      rowField("pl-id-3", "login_id", "Portal login id", { required: true }) +
      rowField("pl-pw", "password", "New temporary password", { type: "password", required: true, autocomplete: "new-password" }),
      { submit: "Set password" }));
  return page("Patient portal logins", made + create + manage + backLink("#/admin", "Back to administration"));
}

// ---------- Tests catalogue ----------

export function parseGenes(text) {
  return String(text || "").split(/[\s,;]+/).map((g) => g.trim()).filter(Boolean);
}

export function testsHtml(tests) {
  const rows = Array.isArray(tests) ? tests : [];
  const list = table([
    { label: "Test", render: (t) => esc(t.name) },
    { label: "Assembly", render: (t) => esc(t.assembly) },
    { label: "Genes", render: (t) => `<span class="wrap">${esc((t.genes || []).join(", "))}</span>` },
    { label: "CDSCO class", render: (t) => esc(t.cdsco_class || "") },
    { label: "Status", render: (t) => badge(labelFor({ active: "Active", retired: "Retired" }, t.status), t.status === "retired" ? "muted" : "ok") },
    { label: "Retire", render: (t) => t.status === "retired" ? "" : `<button type="button" class="btn btn-small btn-danger" data-action="admin-test-retire" data-id="${esc(t.test_id)}" data-name="${esc(t.name)}">Retire test</button>` },
  ], rows, { emptyText: "No tests in the catalogue yet." });
  const add = section("Add a test", form("admin-test-new",
    field("name", "Test name", { required: true }) +
    field("assembly", "Genome assembly", { options: [["GRCh38", "GRCh38"], ["GRCh37", "GRCh37"]], required: true }) +
    field("genes", "Genes", { type: "textarea", required: true, hint: "Gene symbols, separated by commas or new lines." }) +
    field("cdsco_class", "CDSCO class"),
    { submit: "Add test" }));
  return page("Tests catalogue", list + add + backLink("#/admin", "Back to administration"), { lede: "Tests that staff can order. Retired tests stay on past orders." });
}

// ---------- Organisation ----------

export function organisationHtml(org) {
  const o = org || {};
  const address = [o.address_line1, o.address_line2, o.city, o.region, o.postal_code, o.country].filter(Boolean).join(", ");
  const facts = dl([
    ["Name", esc(o.name)],
    o.org_code ? ["Organisation code", esc(o.org_code)] : null,
    ["Status", esc(o.disabled ? "Disabled" : labelFor({}, o.status || "active"))],
    ["Address", esc(address || "Not recorded")],
    ["Phone", esc(o.phone || "Not recorded")],
    ["General email", esc(o.general_email || "Not recorded")],
    ["Authorised contact", esc([o.authorised_contact_name, o.authorised_contact_email, o.authorised_contact_phone].filter(Boolean).join(", ") || "Not recorded")],
    ["Registered", esc(fmtDateTime(o.created_at))],
    o.updated_at ? ["Last changed", esc(fmtDateTime(o.updated_at))] : null,
  ]);
  return page("Organisation", notice("GEPER Labs support keeps these details. To correct one, open a support request.", "info") + facts +
    `<p><a class="btn" href="#/support/new">Open a support request</a></p>` + backLink("#/admin", "Back to administration"));
}

// ---------- System updates ----------

export function systemHtml(s) {
  const st = s || {};
  const urgent = st.urgent_update_waiting ? notice("An urgent update is waiting to be installed. Contact GEPER Labs support to arrange it.", "danger") : "";
  const inst = st.installed || {};
  const data = st.data || {};
  const facts = dl([
    ["Status", esc(labelFor(SYSTEM_STATE_LABELS, st.state))],
    ["Installed version", esc(inst.version || "Not recorded")],
    inst.installed_at ? ["Installed", esc(fmtDateTime(inst.installed_at))] : null,
    ["Reference data released", esc(data.released_on || "Not recorded")],
    data.age_days !== undefined && data.age_days !== null ? ["Reference data age", esc(`${data.age_days} days (limit ${data.max_age_days} days)`)] : null,
    data.state ? ["Reference data state", esc(labelFor({ ok: "Current", stale: "Out of date", expired: "Out of date" }, data.state))] : null,
    ["Rollback available", esc(st.rollback_available === true ? "Yes" : st.rollback_available === false ? "No" : "Not recorded")],
    ["Last checked", esc(fmtDateTime(st.checked_at))],
  ]);
  const waiting = section("Updates waiting", table([
    { label: "Version", render: (w) => esc(w.version) },
    { label: "Kind", render: (w) => esc(labelFor({}, w.kind)) },
    { label: "Urgent", render: (w) => w.urgent ? badge("Urgent", "danger") : esc("No") },
    { label: "Notes", render: (w) => esc(w.notes) },
  ], st.waiting_to_install || [], { emptyText: "No updates waiting." }));
  return page("System updates", urgent + facts + waiting + backLink("#/admin", "Back to administration"), { lede: "Read only. GEPER Labs installs updates." });
}

// ---------- Activity ----------

export function activityHtml(data, query = {}) {
  const filter = `<form data-form="admin-activity-filter" class="inline-form" novalidate>${field("action", "Action", { value: query.action || "", hint: "An action name, for example role.assigned." })}<div class="form-actions"><button class="btn" type="submit">Show</button></div></form>`;
  const rows = (data && data.items) || [];
  const list = table([
    { label: "When", render: (a) => esc(fmtDateTime(a.timestamp)) },
    { label: "Action", render: (a) => esc(String(a.action || "").replace(/[._]/g, " ")) },
    { label: "By", render: (a) => esc(a.actor_kind === "user" ? (a.actor_user_id || "") : labelFor({ system: "System", geper: "GEPER Labs support" }, a.actor_kind)) },
    { label: "On", render: (a) => esc([a.resource_type, a.resource_id].filter(Boolean).join(" ")) },
    { label: "Outcome", render: (a) => esc(a.outcome || "") },
  ], rows, { emptyText: "No activity." });
  const older = data && data.next_before ? `<p><a class="btn" href="${esc("#/admin/activity" + qs({ before: data.next_before, action: query.action }))}">Older</a></p>` : "";
  return page("Activity", errorNotice(data) + filter + list + older + backLink("#/admin", "Back to administration"));
}

// ---------- Hospital network ----------

export function networkHtml(data) {
  const d = data || {};
  const ranges = d.ranges || [];
  const top = notice("The staff console only works from the network addresses listed here. Staff on any other network can't sign in.", "info");
  const setup = d.setup_networks_in_use ? notice("The temporary set-up networks are in use. Once the hospital's own ranges are added, ask GEPER Labs support to clear the set-up networks.", "warn") : "";
  const mine = d.your_address_allowed === false ? notice("The address you are using now is not on this list. Add the range your computer is on first.", "warn") : "";
  const first = ranges.length === 0 ? `<p class="hint">The first range you add must include the address you are using now, so that you don't lock yourself out.</p>` : "";
  const list = table([
    { label: "Range", render: (r) => `<code>${esc(r.cidr)}</code>` },
    { label: "Name", render: (r) => esc(r.label) },
    { label: "Added", render: (r) => esc(fmtDateTime(r.added_at)) },
    { label: "Remove", render: (r) => `<form data-form="admin-network-remove" data-id="${esc(r.range_id)}" data-cidr="${esc(r.cidr)}" class="inline-form" novalidate>${codeField(`nr-code-${r.range_id}`, { required: true })}<div class="form-actions"><button type="submit" class="btn btn-small btn-danger">Remove range</button></div></form>` },
  ], ranges, { emptyText: "No ranges yet." });
  const add = section("Add a range", first + form("admin-network-add",
    field("cidr", "Network range", { required: true, hint: "An address with a prefix, for example 10.20.0.0/16." }) +
    field("label", "Name", { required: true, hint: "For example Main hospital." }) +
    codeField("na-code", { required: true }),
    { submit: "Add range" }));
  return page("Hospital network", top + setup + mine + errorNotice(d) + list + add + backLink("#/admin", "Back to administration"));
}

// ---------- GEPER support ----------

function supportContactLine(contact) {
  const email = contact && contact.email ? String(contact.email) : "";
  return email ? `<p>Email GEPER Labs support at <a href="mailto:${esc(email)}">${esc(email)}</a>.</p>` : "";
}

function warningNotice(text) {
  return text ? `<p class="notice notice-warn" role="note"><strong>${esc(text)}</strong></p>` : "";
}

export function supportListHtml(data, contact, query = {}) {
  const statusOptions = [["", "Any status"], ...Object.entries(SUPPORT_STATUS_LABELS)];
  const filter = `<form data-form="support-filter" class="inline-form" novalidate>${field("status", "Status", { options: statusOptions, value: query.status || "" })}<div class="form-actions"><button class="btn" type="submit">Show</button></div></form>`;
  const rows = (data && data.tickets) || [];
  const list = table([
    { label: "Reference", render: (t) => `<a href="#/support/${encodeURIComponent(String(t.ticket_id))}">${esc(t.reference)}</a>` },
    { label: "Subject", render: (t) => esc(t.subject) },
    { label: "Category", render: (t) => esc(labelFor(SUPPORT_CATEGORY_LABELS, t.category)) },
    { label: "Priority", render: (t) => esc(labelFor(SUPPORT_PRIORITY_LABELS, t.priority)) },
    { label: "Status", render: (t) => badge(labelFor(SUPPORT_STATUS_LABELS, t.status), TICKET_TONES[t.status] || "neutral") },
    { label: "Updated", render: (t) => esc(fmtDateTime(t.updated_at)) },
  ], rows, { emptyText: "No support requests." });
  const limit = Number(query.limit) || 50;
  const offset = Number(query.offset) || 0;
  const prev = offset > 0 ? `<a class="btn" href="${esc("#/support" + qs({ status: query.status, offset: Math.max(0, offset - limit) }))}">Previous</a>` : "";
  const next = rows.length >= limit ? `<a class="btn" href="${esc("#/support" + qs({ status: query.status, offset: offset + limit }))}">Next</a>` : "";
  const nav = prev || next ? `<nav class="pager" aria-label="Pages">${prev}${next}</nav>` : "";
  return page("GEPER Labs support", supportContactLine(contact) + errorNotice(data) + filter + list + nav,
    { actions: `<a class="btn btn-primary" href="#/support/new">New support request</a>`, lede: "Ask GEPER Labs for help with the system. Your requests and their replies are listed here." });
}

export function supportNewHtml(contact, { values = {} } = {}) {
  const c = contact || {};
  const cats = (c.categories || Object.keys(SUPPORT_CATEGORY_LABELS)).map((k) => [k, labelFor(SUPPORT_CATEGORY_LABELS, k)]);
  const pris = (c.priorities || Object.keys(SUPPORT_PRIORITY_LABELS)).map((k) => [k, labelFor(SUPPORT_PRIORITY_LABELS, k)]);
  const types = c.attachment_types || ["image/png", "image/jpeg", "text/plain"];
  const max = Number(c.max_attachment_bytes) || 0;
  const maxText = max ? `${Math.max(1, Math.round(max / 1024))} KB` : "";
  const attach = `<div class="field"><label for="f-attachment">Attachment <span class="optional">(optional)</span></label><p class="hint" id="f-attachment-hint">${esc(`A PNG or JPEG screenshot, or a plain text file${maxText ? `, up to ${maxText}` : ""}. Check that it shows no patient details.`)}</p><input id="f-attachment" name="attachment" type="file" accept="${esc(types.join(","))}" aria-describedby="f-attachment-hint"></div>`;
  const body = warningNotice(c.patient_data_warning) + form("support-new",
    field("subject", "Subject", { required: true, maxlength: 200, value: values.subject || "" }) +
    field("category", "Category", { options: cats, required: true, value: values.category || "" }) +
    field("priority", "Priority", { options: pris, required: true, value: values.priority || "normal" }) +
    field("description", "What happened", { type: "textarea", rows: 8, required: true, maxlength: 10000, value: values.description || "", hint: "What you were doing, what you expected and what you saw instead." }) +
    attach,
    { submit: "Send support request", data: { max: String(max), types: types.join(",") } });
  return page("New support request", supportContactLine(c) + body + backLink("#/support", "Back to support requests"));
}

// The ticket reads as a conversation: GEPER support on the left, the hospital on the
// right, status changes as quiet lines between messages. Order is the server's.
function initials(name) {
  const words = String(name || "").replace(/\(.*?\)/g, " ").split(/\s+/).filter(Boolean);
  return (words.slice(0, 2).map((w) => w[0]).join("") || "?").toUpperCase();
}

function chatMessage({ side, who, when, avatar, body, extra = "" }) {
  return `<li class="chat-msg chat-${side}">
      <span class="chat-avatar" aria-hidden="true">${esc(avatar)}</span>
      <div class="chat-body">
        <p class="chat-meta"><strong>${who}</strong> <span class="chat-time">${when}</span></p>
        <div class="chat-bubble">${body}</div>${extra}
      </div>
    </li>`;
}

function messageHtml(m) {
  const geper = m.author_kind === "geper";
  const who = esc(m.author || (geper ? "GEPER Labs support" : "Your hospital"));
  const when = esc(fmtDateTime(m.created_at));
  if (m.kind === "status_change") {
    return `<li class="chat-event"><p>${who} changed the status from ${esc(labelFor(SUPPORT_STATUS_LABELS, m.from_status))} to ${esc(labelFor(SUPPORT_STATUS_LABELS, m.to_status))}, ${when}.</p>${m.body ? `<p class="chat-event-note">${esc(m.body)}</p>` : ""}</li>`;
  }
  return chatMessage({ side: geper ? "geper" : "hospital", who, when, avatar: geper ? "G" : initials(m.author), body: esc(m.body) });
}

function composer(id, warning) {
  return `<form data-form="support-reply" data-id="${esc(id)}" class="composer" novalidate>
      ${warning}
      <label for="f-body" class="visually-hidden">Your reply</label>
      <textarea id="f-body" name="body" rows="4" required maxlength="10000" placeholder="Write a reply to GEPER Labs support" aria-describedby="f-body-hint"></textarea>
      <div class="composer-bar">
        <p class="hint" id="f-body-hint">GEPER Labs support sees every reply on this request.</p>
        <button type="submit" class="btn btn-primary">Send reply</button>
      </div>
    </form>`;
}

export function supportTicketHtml(t, contact) {
  const k = t || {};
  const id = k.ticket_id;
  const facts = dl([
    ["Reference", `<code>${esc(k.reference)}</code>`],
    ["Status", badge(labelFor(SUPPORT_STATUS_LABELS, k.status), TICKET_TONES[k.status] || "neutral")],
    ["Category", esc(labelFor(SUPPORT_CATEGORY_LABELS, k.category))],
    ["Priority", esc(labelFor(SUPPORT_PRIORITY_LABELS, k.priority))],
    ["Opened by", esc(k.created_by_name || "Not recorded")],
    ["Opened", esc(fmtDateTime(k.created_at))],
    ["Updated", esc(fmtDateTime(k.updated_at))],
  ]);
  const attachment = k.attachment
    ? `<p class="chat-attachment">Attachment: <a href="/admin/support/tickets/${encodeURIComponent(String(id))}/attachment" download>${esc(k.attachment.file_name)}</a> <span class="hint">${esc(`${Math.max(1, Math.round((Number(k.attachment.size_bytes) || 0) / 1024))} KB`)}</span></p>`
    : "";
  // The description opens the conversation as the hospital's first message.
  const opening = chatMessage({
    side: "hospital", who: esc(k.created_by_name || "Your hospital"), when: esc(fmtDateTime(k.created_at)),
    avatar: initials(k.created_by_name || "Your hospital"), body: esc(k.description), extra: attachment,
  });
  const msgs = k.messages || [];
  const thread = `<section class="chat" aria-labelledby="chat-title">
      <h2 id="chat-title" class="visually-hidden">Messages</h2>
      <ol class="chat-thread">${opening}${msgs.map(messageHtml).join("")}</ol>
      ${msgs.length ? "" : `<p class="chat-empty">No replies yet. GEPER Labs support will answer here.</p>`}
      ${k.can_reply ? composer(id, warningNotice(k.patient_data_warning || (contact && contact.patient_data_warning))) : `<p class="chat-closed">This request is not open, so it can't take a reply.</p>`}
    </section>`;
  const buttons = [
    k.can_reopen ? `<button type="button" class="btn" data-action="support-reopen" data-id="${esc(id)}">Reopen request</button>` : "",
    k.can_close ? `<button type="button" class="btn btn-danger" data-action="support-close" data-id="${esc(id)}">Close request</button>` : "",
  ].filter(Boolean).join("");
  const reopenNote = k.can_reopen && k.reopen_until ? `<p class="hint">You can reopen this request until ${esc(fmtDateTime(k.reopen_until))}.</p>` : "";
  const side = `<aside class="ticket-side panel" aria-label="Request details"><h2>Details</h2>${facts}${buttons ? `<div class="ticket-actions">${buttons}</div>` : ""}${reopenNote}</aside>`;
  return page(k.subject || "Support request", supportContactLine(contact) + `<div class="ticket-layout">${thread}${side}</div>` + backLink("#/support", "Back to support requests"));
}

// Check an attachment in the browser before it is read and sent.
export function attachmentProblem(file, { max = 0, types = [] } = {}) {
  if (!file || !file.size) return "";
  if (types.length && !types.includes(file.type)) return CODES.attachment_type_refused;
  if (max && file.size > max) return `The attachment is too large. The limit is ${Math.max(1, Math.round(max / 1024))} KB.`;
  return "";
}

function readBase64(file) {
  return new Promise((resolve, reject) => {
    const r = new FileReader();
    r.onload = () => {
      const s = String(r.result || "");
      const at = s.indexOf(",");
      resolve(at >= 0 ? s.slice(at + 1) : s);
    };
    r.onerror = () => reject(r.error);
    r.readAsDataURL(file);
  });
}

// ---------- Wiring ----------

export function register(ctx) {
  const { api, mount, flash, go, render, soft, need, ApiError } = ctx;
  const enc = encodeURIComponent;

  // Turn known server codes into plain sentences for the form.
  async function call(p) {
    try { return await p; } catch (e) {
      if (e instanceof ApiError && e.status !== 401 && e.code && CODES[e.code]) throw new ApiError(e.status, e.code, CODES[e.code], e.body);
      throw e;
    }
  }
  const ask = (text) => (typeof globalThis.confirm === "function" ? globalThis.confirm(text) : false);
  const bad = (text) => { throw new ApiError(400, "invalid", text); };
  const withCode = (body, v) => { const c = cleanCode(v.totp_code); if (c) body.totp_code = c; return body; };
  const hoursOrFail = (v) => { const h = parseHours(v.expires_in_hours); if (Number.isNaN(h)) bad("Enter a number of hours from 1 to 336."); return h; };
  const userHash = (id) => `#/admin/users/${enc(id)}`;

  const screens = {
    async admin(parts, query) {
      const area = parts[1] || "";
      if (!area) return mount(adminHomeHtml());
      if (area === "staff") {
        const data = await soft(api.get("/admin/staff" + qs({ q: query.q, state: query.state, role: query.role, limit: 50, offset: query.offset })));
        return mount(staffDirectoryHtml(data, query));
      }
      if (area === "users" && parts[2]) return mount(userDetailHtml(await api.get(`/admin/users/${enc(parts[2])}`)));
      if (area === "invitations") {
        if (parts[2] === "new") return mount(invitationNewHtml());
        if (parts[2] && parts[3] === "resend") {
          const list = await soft(api.get("/admin/invitations" + qs({ limit: 200 })));
          const inv = list && Array.isArray(list.items) ? list.items.find((i) => i.invitation_id === parts[2]) : null;
          return mount(invitationResendHtml(inv, parts[2]));
        }
        const data = await soft(api.get("/admin/invitations" + qs({ status: query.status, limit: 50, offset: query.offset })));
        return mount(invitationsHtml(data, query));
      }
      if (area === "patient-logins") return mount(patientLoginsHtml());
      if (area === "tests") return mount(testsHtml(await api.get("/clinic/tests")));
      if (area === "organisation") return mount(organisationHtml(await api.get("/admin/organisation")));
      if (area === "system") return mount(systemHtml(await api.get("/admin/system/update-status")));
      if (area === "activity") {
        const data = await soft(api.get("/admin/activity" + qs({ limit: 50, before: query.before, action: query.action })));
        return mount(activityHtml(data, query));
      }
      if (area === "network") return mount(networkHtml(await soft(api.get("/admin/network-ranges"))));
      return mount(page("Page not found", backLink("#/admin", "Back to administration")));
    },

    async support(parts, query) {
      const contact = await soft(api.get("/admin/support/contact"));
      const c = contact && !contact.error ? contact : null;
      if (parts[1] === "new") return mount(supportNewHtml(c));
      if (parts[1]) return mount(supportTicketHtml(await api.get(`/admin/support/tickets/${enc(parts[1])}`), c));
      const data = await soft(api.get("/admin/support/tickets" + qs({ status: query.status, limit: 50, offset: query.offset })));
      return mount(supportListHtml(data, c, query));
    },
  };

  const handlers = {
    "admin-staff-filter"(v) { go("#/admin/staff" + qs({ q: v.q, state: v.state, role: v.role })); },
    "admin-invitation-filter"(v) { go("#/admin/invitations" + qs({ status: v.status })); },
    "admin-activity-filter"(v) { go("#/admin/activity" + qs({ action: v.action })); },
    "support-filter"(v) { go("#/support" + qs({ status: v.status })); },

    async "admin-identity"(v, d) {
      need(v, ["full_name", "registration_number", "hospital"]);
      await call(api.patch(`/admin/users/${enc(d.id)}`, { full_name: v.full_name, registration_number: v.registration_number, hospital: v.hospital }));
      flash("Identity saved."); go(userHash(d.id));
    },
    async "admin-role-add"(v, d) {
      need(v, ["role"]);
      if (needsStepUp(v.role) && !cleanCode(v.totp_code)) bad(`Enter a fresh code from your authenticator app to give the ${roleLabel(v.role)} role.`);
      if (v.role === "Approver" && !v.basis) bad("Give the qualification basis for the Approver role.");
      const body = withCode({ role: v.role }, v);
      if (v.basis) body.basis = v.basis;
      await call(api.post(`/admin/users/${enc(d.id)}/roles`, body));
      flash(`${roleLabel(v.role)} role added.`); go(userHash(d.id));
    },
    async "admin-role-remove"(v, d) {
      if (!ask(`Remove the ${roleLabel(d.role)} role from this person? They lose what the role allows straight away.`)) return;
      await call(api.request("DELETE", `/admin/users/${enc(d.id)}/roles/${enc(d.role)}`, { body: withCode({}, v) }));
      flash(`${roleLabel(d.role)} role removed.`); go(userHash(d.id));
    },
    async "admin-password-reset"(v, d) {
      const h = hoursOrFail(v);
      const body = withCode({}, v);
      if (h !== undefined) body.expires_in_hours = h;
      const inv = await call(api.post(`/admin/users/${enc(d.id)}/password-reset-invitation`, body));
      mount(invitationIssuedHtml(inv, { back: userHash(d.id) }));
    },
    async "admin-mfa-recovery-request"(v, d) {
      const body = withCode({}, v);
      for (const k of ["method", "reference", "verified_by"]) if (v[k]) body[k] = v[k];
      await call(api.post(`/admin/users/${enc(d.id)}/mfa-recovery/request`, body));
      flash("Recovery request recorded. A different administrator must approve it."); go(userHash(d.id));
    },
    async "admin-mfa-recovery-approve"(v, d) {
      const body = withCode({}, v);
      for (const k of ["method", "reference", "verified_by"]) if (v[k]) body[k] = v[k];
      const issued = await call(api.post(`/admin/users/${enc(d.id)}/mfa-recovery/approve`, body));
      mount(enrolmentCodeHtml(issued, { recovery: true, userId: d.id }));
    },

    async "admin-invitation-new"(v) {
      need(v, ["email"]);
      const roles = rolesFromValues(v);
      if (!roles.length) bad("Choose at least one role.");
      if (roles.some(needsStepUp) && !cleanCode(v.totp_code)) bad("Enter a fresh code from your authenticator app to invite an Approver or Administrator.");
      if (roles.includes("Approver") && !v.approver_basis) bad("Give the qualification basis for the Approver role.");
      const h = hoursOrFail(v);
      const body = withCode({ email: v.email, roles }, v);
      if (v.approver_basis) body.approver_basis = v.approver_basis;
      if (h !== undefined) body.expires_in_hours = h;
      const inv = await call(api.post("/admin/invitations", body));
      mount(invitationIssuedHtml(inv));
    },
    async "admin-invitation-resend"(v, d) {
      const h = hoursOrFail(v);
      const body = withCode({}, v);
      if (h !== undefined) body.expires_in_hours = h;
      const inv = await call(api.post(`/admin/invitations/${enc(d.id)}/resend`, body));
      mount(invitationIssuedHtml(inv));
    },

    async "admin-patient-login-new"(v) {
      need(v, ["patient_id", "email", "password"]);
      const made = await call(api.post(`/admin/patients/${enc(v.patient_id)}/logins`, { email: v.email, password: v.password }));
      mount(patientLoginsHtml({ created: made && made.patient_login_id }));
    },
    async "admin-patient-login-disabled"(v) {
      need(v, ["login_id"]);
      const disabled = v.disabled !== "false";
      if (disabled && !ask("Disable this portal login? The patient can't sign in until it is enabled again.")) return;
      await call(api.post(`/admin/patient-logins/${enc(v.login_id)}/disabled`, { disabled }));
      flash(disabled ? "Portal login disabled." : "Portal login enabled."); render();
    },
    async "admin-patient-login-unlock"(v) {
      need(v, ["login_id"]);
      await call(api.post(`/admin/patient-logins/${enc(v.login_id)}/unlock`));
      flash("Portal login unlocked."); render();
    },
    async "admin-patient-login-password"(v) {
      need(v, ["login_id", "password"]);
      await call(api.post(`/admin/patient-logins/${enc(v.login_id)}/password`, { password: v.password }));
      flash("Password set. Give it to the patient in person."); render();
    },

    async "admin-test-new"(v) {
      need(v, ["name", "assembly", "genes"]);
      const genes = parseGenes(v.genes);
      if (!genes.length) bad("List at least one gene.");
      const body = { name: v.name, assembly: v.assembly, genes };
      if (v.cdsco_class) body.cdsco_class = v.cdsco_class;
      await call(api.post("/admin/tests", body));
      flash("Test added."); render();
    },

    async "admin-network-add"(v) {
      need(v, ["cidr", "label", "totp_code"]);
      await call(api.post("/admin/network-ranges", { cidr: v.cidr, label: v.label, totp_code: cleanCode(v.totp_code) }));
      flash("Range added."); render();
    },
    async "admin-network-remove"(v, d) {
      need(v, ["totp_code"]);
      if (!ask(`Remove the range ${d.cidr}? Staff on that network will no longer be able to use the console.`)) return;
      await call(api.post(`/admin/network-ranges/${enc(d.id)}/remove`, { totp_code: cleanCode(v.totp_code) }));
      flash("Range removed."); render();
    },

    async "support-new"(v, d) {
      need(v, ["subject", "category", "priority", "description"]);
      if (v.subject.length > 200) bad(CODES.invalid_support_subject);
      if (v.description.length > 10000) bad(CODES.invalid_support_description);
      const body = { subject: v.subject, category: v.category, priority: v.priority, description: v.description };
      const file = v.attachment && typeof v.attachment === "object" ? v.attachment : null;
      if (file && file.size) {
        const types = String(d.types || "").split(",").filter(Boolean);
        const problem = attachmentProblem(file, { max: Number(d.max) || 0, types });
        if (problem) bad(problem);
        body.attachment = { file_name: file.name, content_type: file.type, content_base64: await readBase64(file) };
      }
      const made = await call(api.post("/admin/support/tickets", body));
      flash("Support request sent. GEPER Labs support will reply here.");
      go(made && made.ticket_id ? `#/support/${enc(made.ticket_id)}` : "#/support");
    },
    async "support-reply"(v, d) {
      need(v, ["body"]);
      await call(api.post(`/admin/support/tickets/${enc(d.id)}/replies`, { body: v.body }));
      flash("Reply sent."); render();
    },
  };

  const actions = {
    async "admin-user-disabled"(d) {
      const disabled = d.disabled === "true";
      if (disabled && !ask("Disable this account? The person is signed out and can't sign in until it is enabled again.")) return;
      await call(api.post(`/admin/users/${enc(d.id)}/disabled`, { disabled }));
      flash(disabled ? "Account disabled." : "Account enabled."); render();
    },
    async "admin-user-unlock"(d) {
      await call(api.post(`/admin/users/${enc(d.id)}/unlock`));
      flash("Account unlocked."); render();
    },
    async "admin-mfa-code"(d) {
      const issued = await call(api.post(`/admin/users/${enc(d.id)}/mfa-enrolment-code`));
      mount(enrolmentCodeHtml(issued, { userId: d.id }));
    },
    async "admin-invitation-revoke"(d) {
      if (!ask("Revoke this invitation? Its activation token stops working.")) return;
      await call(api.post(`/admin/invitations/${enc(d.id)}/revocation`));
      flash("Invitation revoked."); render();
    },
    async "admin-test-retire"(d) {
      if (!ask(`Retire ${d.name || "this test"}? It can no longer be ordered. Past orders keep it.`)) return;
      await call(api.post(`/admin/tests/${enc(d.id)}/retirement`));
      flash("Test retired."); render();
    },
    async "admin-copy"(d) {
      const el = typeof document !== "undefined" ? document.getElementById(d.target) : null;
      try {
        await navigator.clipboard.writeText(el ? el.textContent : "");
        el.insertAdjacentHTML("afterend", ` <span class="hint" role="status">Copied.</span>`);
      } catch {
        throw new ApiError(0, "copy_failed", "Couldn't copy. Select the text and copy it yourself.");
      }
    },
    async "support-close"(d) {
      if (!ask("Close this support request? You can reopen it for a short time afterwards.")) return;
      await call(api.post(`/admin/support/tickets/${enc(d.id)}/close`));
      flash("Request closed."); render();
    },
    async "support-reopen"(d) {
      await call(api.post(`/admin/support/tickets/${enc(d.id)}/reopen`));
      flash("Request reopened."); render();
    },
  };

  return { screens, handlers, actions };
}
