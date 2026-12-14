// Administration and GEPER support screens: plain `node --test`, no DOM. Data here is made up for the test.
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

import * as admin from "../js/admin.js";
import { ApiError } from "../js/api.js";

const here = dirname(fileURLToPath(import.meta.url));
const src = readFileSync(join(here, "..", "js", "admin.js"), "utf8");
const h1s = (html) => (html.match(/<h1[\s>]/g) || []).length;
const evil = `<img src=x onerror=alert(1)>`;

const user = (extra = {}) => ({
  user_id: "u-1", email: "a@example.test", full_name: "Asha Rao", registration_number: "R1", hospital: "Test hospital",
  disabled: false, mfa_enrolled: true, locked_until: null, password_changed_at: "2026-01-01T00:00:00Z",
  created_at: "2026-01-01T00:00:00Z", updated_at: "2026-01-01T00:00:00Z",
  roles: [{ role: "Orderer", assigned_at: "2026-01-02T00:00:00Z", assigned_by: "u-2" }, { role: "Approver", assigned_at: "2026-01-02T00:00:00Z", assigned_by: "u-2", basis: "MD" }],
  ...extra,
});
const contact = { email: "support@geper.in", categories: ["sign_in_or_access", "other"], priorities: ["low", "normal", "high", "urgent"], max_attachment_bytes: 2097152, attachment_types: ["image/png", "image/jpeg", "text/plain"], patient_data_warning: "Do not include patient names, MRNs, dates of birth or report contents." };
const ticket = (extra = {}) => ({
  ticket_id: "t-1", reference: "GS-0001", subject: "Cannot sign in", category: "sign_in_or_access", priority: "high", description: "Details",
  status: "waiting_on_hospital", created_by: "u-1", created_by_name: "Asha Rao", created_at: "2026-01-01T00:00:00Z", updated_at: "2026-01-02T00:00:00Z",
  status_changed_at: "2026-01-02T00:00:00Z", assigned_to: null, attachment: null,
  messages: [
    { message_id: "m1", kind: "reply", body: "Please try again", from_status: null, to_status: null, author_kind: "geper", author: "GEPER support (Ravi)", created_at: "2026-01-02T00:00:00Z" },
    { message_id: "m2", kind: "status_change", body: null, from_status: "open", to_status: "waiting_on_hospital", author_kind: "geper", author: "GEPER support (Ravi)", created_at: "2026-01-02T00:00:00Z" },
  ],
  can_reply: true, can_close: true, can_reopen: false, reopen_until: null, patient_data_warning: contact.patient_data_warning,
  ...extra,
});

function allScreens() {
  return [
    admin.adminHomeHtml(),
    admin.staffDirectoryHtml({ items: [{ kind: "user", id: "u-1", email: "a@x", full_name: "A", state: "active", created_at: null, roles: ["Orderer"], password_reset_pending: false }], total: 1, limit: 50, offset: 0 }),
    admin.userDetailHtml(user()),
    admin.invitationsHtml({ items: [], total: 0, limit: 50, offset: 0 }),
    admin.invitationNewHtml(),
    admin.invitationResendHtml(null, "i-1"),
    admin.invitationIssuedHtml({ invitation_id: "i", email: "a@x", purpose: "invitation", roles: ["Orderer"], expires_at: null, activation_token: "tok" }),
    admin.enrolmentCodeHtml({ code: "123", expires_at: null }),
    admin.patientLoginsHtml(),
    admin.testsHtml([]),
    admin.organisationHtml({ org_id: "o", name: "Hosp", created_at: null, disabled: false }),
    admin.systemHtml({ state: "ok", waiting_to_install: [] }),
    admin.activityHtml({ items: [] }),
    admin.networkHtml({ ranges: [], setup_networks_in_use: false, your_address_allowed: true }),
    admin.supportListHtml({ tickets: [] }, contact),
    admin.supportNewHtml(contact),
    admin.supportTicketHtml(ticket(), contact),
  ];
}

test("every admin screen has exactly one h1", () => {
  for (const p of allScreens()) assert.equal(h1s(p), 1, p.slice(0, 160));
});

test("admin screens escape server text", () => {
  const pages = [
    admin.staffDirectoryHtml({ items: [{ kind: "user", id: evil, email: evil, full_name: evil, state: evil, created_at: null, roles: [evil], password_reset_pending: true }], total: 1, limit: 50, offset: 0 }, { q: evil }),
    admin.userDetailHtml(user({ user_id: evil, email: evil, full_name: evil, registration_number: evil, hospital: evil, roles: [{ role: evil, basis: evil, assigned_at: null }] })),
    admin.invitationsHtml({ items: [{ invitation_id: evil, email: evil, purpose: evil, roles: [evil], status: "pending", expires_at: null }] }),
    admin.invitationIssuedHtml({ email: evil, roles: [evil], activation_token: evil }),
    admin.testsHtml([{ test_id: evil, name: evil, assembly: evil, genes: [evil], cdsco_class: evil, status: "active" }]),
    admin.organisationHtml({ name: evil, address_line1: evil, phone: evil }),
    admin.systemHtml({ state: evil, installed: { version: evil }, waiting_to_install: [{ version: evil, kind: evil, urgent: true, notes: evil }] }),
    admin.activityHtml({ items: [{ action: evil, actor_kind: "user", actor_user_id: evil, resource_type: evil, outcome: evil }], next_before: evil }, { action: evil }),
    admin.networkHtml({ ranges: [{ range_id: evil, cidr: evil, label: evil, added_at: null }], setup_networks_in_use: true, your_address_allowed: false }),
    admin.supportListHtml({ tickets: [{ ticket_id: evil, reference: evil, subject: evil, category: evil, priority: evil, status: evil }] }, { email: evil }),
    admin.supportNewHtml({ ...contact, email: evil, patient_data_warning: evil }),
    admin.supportTicketHtml(ticket({ subject: evil, description: evil, attachment: { file_name: evil, size_bytes: 10 }, messages: [{ kind: "reply", body: evil, author: evil }] }), contact),
  ];
  for (const p of pages) assert.ok(!p.includes("<img"), p.slice(0, 200));
});

test("one-time token is shown once with a Copy button and the not-shown-again line", () => {
  const html = admin.invitationIssuedHtml({ invitation_id: "i-1", email: "a@x", purpose: "invitation", roles: ["Orderer"], expires_at: "2026-02-01T00:00:00Z", activation_token: "TOKEN-123" });
  assert.equal(html.split("TOKEN-123").length - 1, 1, "token appears exactly once");
  assert.match(html, /data-action="admin-copy"/);
  assert.match(html, />Copy</);
  assert.match(html, /won&#39;t be shown again/);
  const code = admin.enrolmentCodeHtml({ code: "C0DE", expires_at: null }, { recovery: true, userId: "u-1" });
  assert.equal(code.split("C0DE").length - 1, 1);
  assert.match(code, /Recovery code/);
  assert.match(code, /won&#39;t be shown again/);
});

test("step-up code field is on the grant forms, with a hint naming Approver and Administrator", () => {
  assert.ok(admin.needsStepUp("Approver") && admin.needsStepUp("Administrator"));
  assert.ok(!admin.needsStepUp("Orderer"));
  const grant = admin.roleGrantFormHtml("u-1");
  assert.match(grant, /name="totp_code"/);
  assert.match(grant, /Approver or Administrator/);
  const inv = admin.invitationNewHtml();
  assert.match(inv, /name="totp_code"/);
  assert.match(inv, /Approver or Administrator/);
  // Removing a step-up role asks for a code; removing an ordinary role does not.
  const detail = admin.userDetailHtml(user({ roles: [{ role: "Orderer", assigned_at: null }] }));
  const removeForms = detail.match(/<form data-form="admin-role-remove"[\s\S]*?<\/form>/g) || [];
  assert.equal(removeForms.length, 1);
  assert.ok(!removeForms[0].includes("totp_code"));
  const detail2 = admin.userDetailHtml(user());
  const forms2 = detail2.match(/<form data-form="admin-role-remove"[\s\S]*?<\/form>/g) || [];
  assert.ok(forms2.some((f) => f.includes('data-role="Approver"') && f.includes("totp_code")));
});

test("user detail says recovery approval needs a different administrator and offers disable", () => {
  const html = admin.userDetailHtml(user());
  assert.match(html, /different administrator/i);
  assert.match(html, /Disable account/);
  assert.match(admin.userDetailHtml(user({ disabled: true })), /Enable account/);
  assert.match(admin.userDetailHtml(user({ locked_until: "2099-01-01T00:00:00Z" })), /Unlock account/);
});

test("invitation roles come from the checkboxes", () => {
  assert.deepEqual(admin.rolesFromValues({ email: "a", "role:Orderer": "on", "role:Approver": "on", "role:Bogus": "on" }), ["Orderer", "Approver"]);
  assert.equal(admin.parseHours(""), undefined);
  assert.ok(Number.isNaN(admin.parseHours("400")));
  assert.deepEqual(admin.parseGenes("BRCA1, BRCA2\nTP53"), ["BRCA1", "BRCA2", "TP53"]);
});

test("network screen explains the allow list, the set-up networks and the lockout", () => {
  const plain = admin.networkHtml({ ranges: [], setup_networks_in_use: false, your_address_allowed: true });
  assert.match(plain, /only works from the network addresses listed here/);
  assert.ok(!plain.includes("set-up networks are in use"));
  assert.match(plain, /first range you add must include the address you are using now/);
  const setup = admin.networkHtml({ ranges: [], setup_networks_in_use: true, your_address_allowed: true });
  assert.match(setup, /temporary set-up networks are in use/);
  assert.match(setup, /notice-warn/);
  const outside = admin.networkHtml({ ranges: [{ range_id: "r1", cidr: "10.0.0.0/8", label: "Main", added_at: null }], setup_networks_in_use: false, your_address_allowed: false });
  assert.match(outside, /address you are using now is not on this list/);
  assert.match(outside, /Remove range/);
  assert.match(admin.CODES.network_range_lockout, /must include the address you are using now/);
  assert.ok(admin.CODES.invalid_network_range && admin.CODES.invalid_network_label && admin.CODES.network_range_exists);
});

test("support forms both carry the patient-data warning", () => {
  const nw = admin.supportNewHtml(contact);
  assert.ok(nw.includes(contact.patient_data_warning));
  assert.match(nw, /type="file"/);
  const t = admin.supportTicketHtml(ticket(), contact);
  assert.ok(t.includes(contact.patient_data_warning));
  assert.match(t, /data-form="support-reply"/);
});

test("support shows a mailto link with the email from the contact response", () => {
  for (const html of [admin.supportListHtml({ tickets: [] }, contact), admin.supportNewHtml(contact), admin.supportTicketHtml(ticket(), contact)]) {
    assert.match(html, /Email GEPER Labs support at <a href="mailto:support@geper\.in">support@geper\.in<\/a>/);
  }
});

test("reply, close and reopen follow can_reply, can_close and can_reopen", () => {
  const none = admin.supportTicketHtml(ticket({ can_reply: false, can_close: false, can_reopen: false }), contact);
  assert.ok(!none.includes('data-form="support-reply"'));
  assert.ok(!none.includes("support-close"));
  assert.ok(!none.includes("support-reopen"));
  const all = admin.supportTicketHtml(ticket({ can_reply: true, can_close: true, can_reopen: true, reopen_until: "2026-03-01T00:00:00Z" }), contact);
  assert.match(all, /data-form="support-reply"/);
  assert.match(all, /data-action="support-close"/);
  assert.match(all, /data-action="support-reopen"/);
  assert.match(all, /reopen this request until/);
  const att = admin.supportTicketHtml(ticket({ attachment: { file_name: "shot.png", content_type: "image/png", size_bytes: 2048, uploaded_at: null } }), contact);
  assert.match(att, /<a href="\/admin\/support\/tickets\/t-1\/attachment" download>shot\.png<\/a>/);
});

test("support labels are plain words", () => {
  assert.equal(admin.labelFor(admin.SUPPORT_CATEGORY_LABELS, "sign_in_or_access"), "Sign-in or access");
  assert.equal(admin.labelFor(admin.SUPPORT_STATUS_LABELS, "waiting_on_hospital"), "Waiting on you");
  assert.equal(admin.labelFor(admin.SUPPORT_STATUS_LABELS, "in_progress"), "In progress");
  assert.equal(admin.labelFor(admin.SUPPORT_PRIORITY_LABELS, "urgent"), "Urgent");
  assert.equal(admin.labelFor({}, "some_new_value"), "Some new value");
  const list = admin.supportListHtml({ tickets: [{ ticket_id: "t", reference: "GS-1", subject: "S", category: "sign_in_or_access", priority: "normal", status: "waiting_on_hospital", updated_at: null }] }, contact);
  assert.match(list, /Sign-in or access/);
  assert.match(list, /Waiting on you/);
  assert.ok(!list.includes(">waiting_on_hospital<"));
  const t = admin.supportTicketHtml(ticket(), contact);
  assert.match(t, /changed the status from Open to Waiting on you/);
  assert.match(t, /GEPER support \(Ravi\)/);
});

test("attachments are checked in the browser for type and size", () => {
  const opts = { max: 1000, types: contact.attachment_types };
  assert.equal(admin.attachmentProblem({ size: 10, type: "image/png" }, opts), "");
  assert.match(admin.attachmentProblem({ size: 10, type: "application/pdf" }, opts), /PNG or JPEG/);
  assert.match(admin.attachmentProblem({ size: 5000, type: "image/png" }, opts), /too large/);
  assert.equal(admin.attachmentProblem({ size: 0, type: "" }, opts), "");
});

test("register wires prefixed screens, forms and buttons, and maps server codes", async () => {
  const calls = [];
  const fail = new ApiError(409, "network_range_lockout", "Conflict");
  const api = {
    get: async () => ({}),
    post: async (p, b) => { calls.push(["POST", p, b]); if (p === "/admin/network-ranges") throw fail; return { activation_token: "T", roles: [] }; },
    patch: async () => null,
    request: async (m, p, o) => { calls.push([m, p, o && o.body]); return null; },
  };
  let mounted = "";
  const ctx = { api, state: {}, mount: (h) => { mounted = h; }, flash: () => {}, go: () => {}, render: () => {}, soft: (p) => p, need: () => {}, msg: (e) => e.message, ApiError };
  const r = admin.register(ctx);
  assert.deepEqual(Object.keys(r.screens).sort(), ["admin", "support"]);
  for (const k of [...Object.keys(r.handlers), ...Object.keys(r.actions)]) assert.match(k, /^(admin|support)-/);
  await assert.rejects(r.handlers["admin-network-add"]({ cidr: "10.0.0.0/8", label: "Main", totp_code: "123 456" }), (e) => e.code === "network_range_lockout" && /address you are using now/.test(e.message));
  assert.deepEqual(calls.at(-1), ["POST", "/admin/network-ranges", { cidr: "10.0.0.0/8", label: "Main", totp_code: "123456" }]);
  await assert.rejects(r.handlers["admin-role-add"]({ role: "Administrator" }, { id: "u-1" }), /authenticator/);
  await r.handlers["admin-invitation-new"]({ email: "a@x", "role:Orderer": "on" });
  assert.deepEqual(calls.at(-1), ["POST", "/admin/invitations", { email: "a@x", roles: ["Orderer"] }]);
  assert.match(mounted, /won&#39;t be shown again/);
  const saved = globalThis.confirm;
  globalThis.confirm = () => true;
  try {
    await r.handlers["admin-role-remove"]({ totp_code: "111111" }, { id: "u-1", role: "Legal and Privacy" });
    assert.deepEqual(calls.at(-1), ["DELETE", "/admin/users/u-1/roles/Legal%20and%20Privacy", { totp_code: "111111" }]);
  } finally { globalThis.confirm = saved; }
});

test("admin.js has no em dash or en dash, no exclamation marks in copy", () => {
  assert.ok(!src.includes("—"), "em dash found");
  assert.ok(!src.includes("–"), "en dash found");
  const strings = src.match(/"[^"\n]*"|`[^`\n]*`/g) || [];
  for (const s of strings) assert.ok(!/[A-Za-z.]!\s|[a-z]!["`]/.test(s), s);
});

test("a support ticket reads as a conversation", () => {
  const t = admin.supportTicketHtml(ticket({ description: "It broke", created_by_name: "Dr Meera Iyer" }), contact);
  // The description opens the thread as the hospital's own message.
  assert.match(t, /<li class="chat-msg chat-hospital">[\s\S]*?Dr Meera Iyer[\s\S]*?It broke/);
  assert.match(t, /<li class="chat-msg chat-geper">[\s\S]*?GEPER support \(Ravi\)[\s\S]*?Please try again/);
  assert.match(t, /<li class="chat-event">/);
  assert.match(t, /<span class="chat-avatar" aria-hidden="true">DM<\/span>/);
  const closed = admin.supportTicketHtml(ticket({ can_reply: false }), contact);
  assert.match(closed, /can't take a reply/);
});
