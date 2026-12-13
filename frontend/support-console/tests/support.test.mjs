// Support console tests: plain `node --test`, no DOM. Data here is made up for the test.
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync, readdirSync, statSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

import * as views from "../js/views.js";
import { esc, qs, STATUS_LABELS, CATEGORY_LABELS, PRIORITY_LABELS } from "../js/util.js";
import { ApiError, parseError, friendlyMessage, signInMessage, createClient, CODE_MESSAGES } from "../js/api.js";

const here = dirname(fileURLToPath(import.meta.url));
const root = join(here, "..");
const h1s = (html) => (html.match(/<h1[\s>]/g) || []).length;
const me = { operator_id: "op-1", email: "a@geper.test", display_name: "Asha", role: "operator" };

function ticket(extra = {}) {
  return {
    ticket_id: "11111111-2222-3333-4444-555555555555", reference: "GS-11111111", org_id: "org-a", organisation_name: "City Hospital",
    subject: "Cannot sign in", category: "sign_in_or_access", priority: "normal", status: "open", created_by_name: "Admin One",
    created_at: "2026-12-01T10:00:00Z", updated_at: "2026-12-02T10:00:00Z", status_changed_at: "2026-12-01T10:00:00Z",
    assigned_operator_id: null, assigned_name: null, has_attachment: false, reply_count: 0, ...extra,
  };
}
function detail(extra = {}) {
  return { ...ticket(), description: "Staff cannot sign in since this morning.", attachment: null, messages: [], ...extra };
}

test("esc escapes the five HTML characters and blanks null", () => {
  assert.equal(esc(`<a href="x">'&'</a>`), "&lt;a href=&quot;x&quot;&gt;&#39;&amp;&#39;&lt;/a&gt;");
  assert.equal(esc(null), "");
  assert.equal(esc(undefined), "");
  assert.equal(esc(0), "0");
});

test("every screen escapes server text", () => {
  const evil = `<img src=x onerror=alert(1)>`;
  const t = ticket({ subject: evil, organisation_name: evil, reference: evil, assigned_operator_id: "op-2", assigned_name: evil, created_by_name: evil, org_id: evil });
  const q = views.queueHtml(me, { tickets: [t] }, {}, { hospitals: [[evil, evil]] });
  assert.ok(!q.includes("<img"), "queue must escape");
  const d = views.ticketHtml(me, detail({
    subject: evil, organisation_name: evil, reference: evil, description: evil, created_by_name: evil, assigned_operator_id: "op-2", assigned_name: evil,
    attachment: { file_name: evil, content_type: evil, size_bytes: 10, uploaded_at: "2026-12-01T10:00:00Z" },
    messages: [
      { message_id: "m1", kind: "reply", body: evil, author_kind: "hospital", author_name: evil, created_at: "2026-12-01T11:00:00Z" },
      { message_id: "m2", kind: "status_change", from_status: evil, to_status: evil, author_kind: "geper", author_name: evil, created_at: "2026-12-01T12:00:00Z" },
    ],
  }), { assignees: [{ operator_id: evil, display_name: evil }], error: evil });
  assert.ok(!d.includes("<img"), "ticket must escape");
  assert.ok(!views.signInHtml({ email: evil, error: evil }).includes("<img"));
  assert.ok(!views.errorHtml(evil).includes("<img"));
  assert.ok(!views.notFoundHtml(evil).includes("<img"));
});

test("each screen function renders exactly one h1", () => {
  const pages = [
    views.signInHtml(),
    views.signInHtml({ error: "x" }),
    views.queueHtml(me, { tickets: [] }, {}),
    views.queueHtml(me, { tickets: [ticket()] }, { status: "open" }),
    views.ticketHtml(me, detail(), { assignees: [] }),
    views.ticketHtml(me, detail({ status: "closed" }), { assignees: [] }),
    views.notFoundHtml(),
    views.errorHtml("Broken."),
  ];
  for (const p of pages) assert.equal(h1s(p), 1, p.slice(0, 120));
});

test("labels are plain words for every status, category and priority", () => {
  assert.equal(views.statusLabel("waiting_on_hospital"), "Waiting on the hospital");
  assert.equal(views.statusLabel("in_progress"), "In progress");
  assert.equal(views.categoryLabel("sign_in_or_access"), "Sign-in or access");
  assert.equal(views.categoryLabel("lab_or_samples"), "Lab or samples");
  assert.equal(views.priorityLabel("urgent"), "Urgent");
  assert.equal(views.statusLabel(""), "Not recorded");
  assert.equal(views.statusLabel("something_new"), "something_new");
  assert.deepEqual(Object.keys(STATUS_LABELS), ["open", "in_progress", "waiting_on_hospital", "resolved", "closed"]);
  assert.deepEqual(Object.keys(CATEGORY_LABELS), ["sign_in_or_access", "reports", "lab_or_samples", "analysis", "integration", "performance", "other"]);
  assert.deepEqual(Object.keys(PRIORITY_LABELS), ["low", "normal", "high", "urgent"]);
  for (const m of [STATUS_LABELS, CATEGORY_LABELS, PRIORITY_LABELS]) for (const v of Object.values(m)) assert.doesNotMatch(v, /_/);
  const html = views.ticketHtml(me, detail({ status: "waiting_on_hospital" }));
  assert.match(html, /Waiting on the hospital/);
});

test("the queue sorts urgent first, then the oldest update", () => {
  const list = [
    ticket({ reference: "A", priority: "normal", updated_at: "2026-12-01T00:00:00Z" }),
    ticket({ reference: "B", priority: "urgent", updated_at: "2026-12-05T00:00:00Z" }),
    ticket({ reference: "C", priority: "urgent", updated_at: "2026-12-02T00:00:00Z" }),
    ticket({ reference: "D", priority: "low", updated_at: "2026-11-01T00:00:00Z" }),
    ticket({ reference: "E", priority: "high", updated_at: "2026-12-09T00:00:00Z" }),
    ticket({ reference: "F", priority: "normal", updated_at: "2026-11-20T00:00:00Z" }),
  ];
  assert.deepEqual(views.sortTickets(list).map((t) => t.reference), ["C", "B", "E", "F", "A", "D"]);
  assert.equal(list[0].reference, "A", "sorting does not change the input");
  const html = views.queueHtml(me, { tickets: list }, {});
  assert.ok(html.indexOf(">C<") < html.indexOf(">B<") && html.indexOf(">B<") < html.indexOf(">D<"));
});

test("the queue filters by status, hospital and assignment", () => {
  const list = [
    ticket({ reference: "A", status: "open", org_id: "org-a", assigned_operator_id: "op-1" }),
    ticket({ reference: "B", status: "resolved", org_id: "org-b", assigned_operator_id: null }),
    ticket({ reference: "C", status: "open", org_id: "org-b", assigned_operator_id: "op-2" }),
  ];
  const refs = (f) => views.filterTickets(list, { meId: "op-1", ...f }).map((t) => t.reference);
  assert.deepEqual(refs({}), ["A", "B", "C"]);
  assert.deepEqual(refs({ status: "open" }), ["A", "C"]);
  assert.deepEqual(refs({ org_id: "org-b" }), ["B", "C"]);
  assert.deepEqual(refs({ assigned: "me" }), ["A"]);
  assert.deepEqual(refs({ assigned: "unassigned" }), ["B"]);
  assert.deepEqual(refs({ status: "open", org_id: "org-b", assigned: "me" }), []);
  assert.deepEqual(views.filterTickets(list, { assigned: "me" }), [], "no operator id, nothing is mine");
});

test("the queue asks the server for the chosen filters and one row more than a page", () => {
  const q = (f) => new URLSearchParams(views.queueQuery(f, "op-1").slice(1));
  assert.equal(q({}).get("limit"), String(views.PAGE_SIZE + 1));
  assert.equal(q({}).has("offset"), false);
  assert.equal(q({ assigned: "me" }).get("assigned_to"), "op-1");
  assert.equal(q({ assigned: "unassigned" }).get("unassigned"), "true");
  assert.equal(q({ assigned: "unassigned" }).has("assigned_to"), false);
  assert.equal(q({ status: "waiting_on_hospital", org_id: "org-a", offset: "50" }).toString(), "status=waiting_on_hospital&org_id=org-a&limit=51&offset=50");
  assert.equal(q({ status: "bogus" }).has("status"), false);
  assert.equal(qs({ a: "", b: null, c: 0 }), "?c=0");
});

test("the hospital filter lists every organisation seen, by name", () => {
  const opts = views.hospitalOptions([ticket({ org_id: "b", organisation_name: "Beta" }), ticket({ org_id: "a", organisation_name: "Alpha" })], [["c", "Gamma"], ["a", "Alpha"]]);
  assert.deepEqual(opts, [["a", "Alpha"], ["b", "Beta"], ["c", "Gamma"]]);
  const html = views.queueHtml(me, { tickets: [ticket()] }, { org_id: "org-a" });
  assert.match(html, /<option value="org-a" selected>City Hospital<\/option>/);
});

test("the pager shows Next only when the server returned more than a page", () => {
  const many = Array.from({ length: views.PAGE_SIZE + 1 }, (_, i) => ticket({ ticket_id: `t${i}`, reference: `R${i}` }));
  const html = views.queueHtml(me, { tickets: many }, { status: "open" });
  assert.match(html, />Next</);
  assert.doesNotMatch(html, />Previous</);
  assert.equal((html.match(/<tr>/g) || []).length, views.PAGE_SIZE + 1, "a header row and one page of rows");
  const second = views.queueHtml(me, { tickets: many.slice(0, 3) }, { offset: "50" });
  assert.match(second, />Previous</);
  assert.doesNotMatch(second, />Next</);
  assert.equal(views.queueHtml(me, { tickets: [ticket()] }, {}).includes('class="pager"'), false);
});

test("the queue shows the columns and who a ticket is assigned to", () => {
  const html = views.queueHtml(me, { tickets: [ticket({ assigned_operator_id: "op-1", assigned_name: "Asha" }), ticket({ ticket_id: "t2", assigned_operator_id: "op-9", assigned_name: "Ravi" })] }, {});
  for (const c of ["Reference", "Hospital", "Subject", "Priority", "Status", "Assigned", "Updated"]) assert.match(html, new RegExp(`<th scope="col">${c}</th>`));
  assert.match(html, /<td>You<\/td>/);
  assert.match(html, /<td>Ravi<\/td>/);
  assert.match(views.queueHtml(me, { tickets: [] }, {}), /No tickets match these filters/);
});

test("the ticket screen has the reply warning, assignment and status controls", () => {
  const html = views.ticketHtml(me, detail({ assigned_operator_id: "op-2", assigned_name: "Ravi" }), { assignees: [{ operator_id: "op-1", display_name: "Asha" }, { operator_id: "op-2", display_name: "Ravi" }] });
  assert.match(html, /goes to the hospital administrator/);
  assert.match(html, /Never ask for patient names/);
  assert.match(html, /data-form="reply"/);
  assert.match(html, /data-action="assign-me"/);
  assert.match(html, /data-action="unassign"/);
  assert.match(html, /<option value="op-2" selected>Ravi<\/option>/);
  assert.match(html, /<option value="waiting_on_hospital">Waiting on the hospital<\/option>/);
  assert.match(html, /<option value="open" selected>Open<\/option>/);
  const mine = views.ticketHtml(me, detail({ assigned_operator_id: "op-1", assigned_name: "Asha" }), { assignees: [] });
  assert.doesNotMatch(mine, /data-action="assign-me"/);
  const none = views.ticketHtml(me, detail(), { assignees: [] });
  assert.doesNotMatch(none, /data-action="unassign"/);
});

test("a closed ticket offers no reply form", () => {
  const html = views.ticketHtml(me, detail({ status: "closed" }));
  assert.doesNotMatch(html, /data-form="reply"/);
  assert.match(html, /This ticket is closed/);
});

test("the attachment is a plain download link to the platform route", () => {
  const html = views.ticketHtml(me, detail({ attachment: { file_name: "screen.png", content_type: "image/png", size_bytes: 2048, uploaded_at: "2026-12-01T10:00:00Z" } }));
  assert.match(html, /<a href="\/platform\/support\/tickets\/11111111-2222-3333-4444-555555555555\/attachment" download>screen\.png<\/a>/);
  assert.match(html, /2\.0 KB/);
  assert.match(views.ticketHtml(me, detail()), /No attachment/);
});

test("the thread names who wrote each message and shows status changes in words", () => {
  const html = views.ticketHtml(me, detail({ messages: [
    { message_id: "m1", kind: "reply", body: "Hello", author_kind: "hospital", author_name: "Admin One", created_at: "2026-12-01T11:00:00Z" },
    { message_id: "m2", kind: "reply", body: "Looking", author_kind: "geper", author_name: "Asha", created_at: "2026-12-01T12:00:00Z" },
    { message_id: "m3", kind: "status_change", from_status: "open", to_status: "waiting_on_hospital", author_kind: "geper", author_name: "Asha", created_at: "2026-12-01T13:00:00Z" },
  ] }));
  assert.match(html, /Admin One, hospital administrator/);
  assert.match(html, /GEPER support \(Asha\)/);
  assert.match(html, /changed the status from Open to Waiting on the hospital\./);
});

test("error codes map to plain sentences", () => {
  const cases = {
    support_ticket_closed: [409, /closed/],
    support_status_unchanged: [409, /already has that status/],
    support_assignment_unchanged: [409, /already assigned/],
    invalid_support_status: [422, /statuses/],
    invalid_support_reply: [422, /reply/],
    invalid_assignee: [422, /can't be assigned/],
  };
  for (const [code, [status, re]] of Object.entries(cases)) {
    const e = parseError(status, { detail: code });
    assert.ok(e instanceof ApiError);
    assert.equal(e.code, code);
    assert.match(e.message, re);
    assert.doesNotMatch(e.message, /_/);
  }
  assert.equal(parseError(401, { detail: "Authentication failed." }).message, "Your session has ended. Sign in again.");
  assert.equal(parseError(422, { detail: [{ loc: ["body", "x"], msg: "bad" }] }).code, "validation_failed");
  assert.match(friendlyMessage(404, null), /not found/);
  assert.match(friendlyMessage(503, null), /server/);
  for (const m of Object.values(CODE_MESSAGES)) assert.doesNotMatch(m, /!/);
});

test("a failed sign-in never says which value was wrong", () => {
  const a = signInMessage(parseError(401, { detail: "Authentication failed." }));
  const b = signInMessage(parseError(422, { detail: [{ loc: ["body", "totp_code"], msg: "too short" }] }));
  assert.equal(a, b);
  assert.doesNotMatch(a, /not found|no account|unknown|does not exist/i);
  assert.match(signInMessage(parseError(429, { detail: "Too many attempts. Try again shortly." })), /Too many attempts/);
});

test("the client sends same-origin credentials and JSON, and a 401 on a ticket sends the page to sign-in", async () => {
  const calls = [];
  let unauth = 0;
  const fetchImpl = async (url, init) => {
    calls.push([url, init]);
    if (url.includes("/tickets")) return { status: 401, ok: false, text: async () => JSON.stringify({ detail: "Authentication failed." }) };
    if (url.endsWith("/auth/me")) return { status: 401, ok: false, text: async () => "{}" };
    return { status: 204, ok: true, text: async () => "" };
  };
  const api = createClient({ fetchImpl, onUnauthorised: () => unauth++ });
  assert.equal(await api.post("/platform/auth/login", { email: "e", password: "p", totp_code: "1" }), null);
  assert.equal(calls[0][1].credentials, "same-origin");
  assert.equal(calls[0][1].method, "POST");
  assert.equal(calls[0][1].headers["Content-Type"], "application/json");
  await assert.rejects(api.get("/platform/auth/me"), (e) => e.status === 401);
  assert.equal(unauth, 0, "a 401 from /auth/me is an answer, not a lapsed session");
  await assert.rejects(api.get("/platform/support/tickets"), (e) => e.status === 401);
  assert.equal(unauth, 1);
  const down = createClient({ fetchImpl: async () => { throw new Error("offline"); } });
  await assert.rejects(down.get("/x"), (e) => e.code === "network_error");
});

test("index.html meets the house standards", () => {
  const html = readFileSync(join(root, "index.html"), "utf8");
  assert.match(html, /<html lang="en">/);
  assert.equal((html.match(/<h1[\s>]/g) || []).length, 1);
  assert.match(html, /<meta name="description" content="[^"]{20,}">/);
  assert.match(html, /<meta name="robots" content="noindex, ?nofollow">/);
  assert.match(html, /<meta name="referrer" content="no-referrer">/);
  assert.match(html, /<link rel="icon" href="favicon\.svg" type="image\/svg\+xml">/);
  const csp = html.match(/http-equiv="Content-Security-Policy" content="([^"]+)"/);
  assert.ok(csp, "CSP meta present");
  assert.equal(csp[1], "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; img-src 'self' data:; base-uri 'none'; form-action 'none'");
  assert.doesNotMatch(html, /<script(?![^>]*\bsrc=)/, "no inline scripts");
  assert.doesNotMatch(html, /\sstyle=/, "no inline styles");
  assert.ok(statSync(join(root, "favicon.svg")).size > 0);
  assert.equal(JSON.parse(readFileSync(join(root, "package.json"), "utf8")).type, "module");
});

test("support.css stays flat: no gradients, no pill shapes", () => {
  const css = readFileSync(join(root, "support.css"), "utf8");
  assert.doesNotMatch(css, /gradient/i);
  for (const m of css.matchAll(/border-radius:\s*([^;]+);/g)) {
    assert.doesNotMatch(m[1], /999|50%|[1-9]\d+px|rem|em\b/, `radius ${m[1]}`);
  }
  assert.match(css, /--radius:\s*4px/);
});

function walk(dir) {
  const out = [];
  for (const name of readdirSync(dir)) {
    if (name === "node_modules") continue;
    const p = join(dir, name);
    if (statSync(p).isDirectory()) out.push(...walk(p));
    else out.push(p);
  }
  return out;
}

test("no file in the folder has an em dash or en dash", () => {
  const files = walk(root);
  assert.ok(files.length >= 9);
  const em = String.fromCharCode(0x2014);
  const en = String.fromCharCode(0x2013);
  for (const f of files) {
    const text = readFileSync(f, "utf8");
    assert.ok(!text.includes(em), `em dash in ${f}`);
    assert.ok(!text.includes(en), `en dash in ${f}`);
  }
});

test("screen copy has no exclamation marks", () => {
  const html = [views.signInHtml(), views.queueHtml(me, { tickets: [ticket()] }, {}), views.ticketHtml(me, detail()), views.notFoundHtml(), views.errorHtml("x")].join("");
  const text = html.replace(/<[^>]+>/g, " ");
  assert.doesNotMatch(text, /!/);
});
