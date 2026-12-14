// Sign-in, first-time authenticator set-up and the forced password change.
// Pure: each function returns HTML or the next step. app.js wires them to the DOM.
// The server answers almost every failure with one generic 401 on purpose, so the
// console never guesses which part was wrong.

import { esc } from "./util.js";

export const STEPS = Object.freeze({ CREDENTIALS: "credentials", ORGANISATION: "organisation", ENROL: "enrol", ENROL_CODE: "enrol_code", PASSWORD: "password" });

// Work out the next sign-in step from the login answer. `err` is an ApiError or null (204).
export function nextStepAfterLogin(err) {
  if (!err) return { step: "done" };
  if (err.status === 409 && err.code === "organisation_choice_required") {
    const orgs = err.body && Array.isArray(err.body.organisations) ? err.body.organisations : [];
    return { step: STEPS.ORGANISATION, organisations: orgs.filter((o) => o && o.org_id).map((o) => ({ org_id: String(o.org_id), name: String(o.name || o.org_id) })) };
  }
  if (err.status === 403 && err.code === "second_factor_enrolment_required") return { step: STEPS.ENROL };
  if (err.status === 429) return { step: STEPS.CREDENTIALS, error: "Too many attempts. Wait a minute and try again." };
  if (err.status === 0) return { step: STEPS.CREDENTIALS, error: err.message };
  return { step: STEPS.CREDENTIALS, error: "Those details didn't work. Check your email, password and the 6-digit code from your authenticator app." };
}

export function loginBody(form) {
  const body = { email: String(form.email || "").trim(), password: String(form.password || "") };
  const code = String(form.totp_code || "").replace(/\s+/g, "");
  if (code) body.totp_code = code;
  if (form.org_id) body.org_id = String(form.org_id);
  return body;
}

function errorBox(message) {
  return message ? `<p class="notice notice-danger" role="alert">${esc(message)}</p>` : "";
}

function field(name, labelText, { type = "text", autocomplete = "", value = "", required = true, hint = "", inputmode = "", pattern = "" } = {}) {
  const id = `f-${name}`;
  return `<div class="field">
    <label for="${id}">${esc(labelText)}</label>
    ${hint ? `<p class="hint" id="${id}-hint">${esc(hint)}</p>` : ""}
    <input id="${id}" name="${esc(name)}" type="${esc(type)}"${autocomplete ? ` autocomplete="${esc(autocomplete)}"` : ""}${inputmode ? ` inputmode="${esc(inputmode)}"` : ""}${pattern ? ` pattern="${esc(pattern)}"` : ""}${required ? " required" : ""}${hint ? ` aria-describedby="${id}-hint"` : ""} value="${esc(value)}">
  </div>`;
}

export function credentialsHtml({ email = "", error = null } = {}) {
  return `<section class="auth-card" aria-labelledby="auth-title">
    <h1 id="auth-title">Sign in to GEPER Labs</h1>
    <p class="lede">For hospital staff. Patients use the patient portal.</p>
    ${errorBox(error)}
    <form data-form="login" novalidate>
      ${field("email", "Work email", { type: "email", autocomplete: "username", value: email })}
      ${field("password", "Password", { type: "password", autocomplete: "current-password" })}
      ${field("totp_code", "Authenticator code", { autocomplete: "one-time-code", inputmode: "numeric", hint: "The 6-digit code from your authenticator app, or one of your backup codes.", required: false })}
      <button type="submit" class="btn btn-primary">Sign in</button>
    </form>
    <p class="small"><a href="#/enrol">Setting up your authenticator for the first time?</a></p>
  </section>`;
}

export function organisationHtml({ organisations = [], error = null } = {}) {
  const options = organisations
    .map((o, i) => `<div class="choice"><input type="radio" id="org-${i}" name="org_id" value="${esc(o.org_id)}"${i === 0 ? " checked" : ""}><label for="org-${i}">${esc(o.name)}</label></div>`)
    .join("");
  return `<section class="auth-card" aria-labelledby="auth-title">
    <h1 id="auth-title">Choose your hospital</h1>
    <p class="lede">Your account works at more than one hospital. Each hospital's records are kept apart.</p>
    ${errorBox(error)}
    <form data-form="organisation">
      <fieldset><legend>Hospital</legend>${options || "<p>No hospital was offered. Go back and sign in again.</p>"}</fieldset>
      <button type="submit" class="btn btn-primary">Continue</button>
      <button type="button" class="btn" data-action="restart-signin">Back</button>
    </form>
  </section>`;
}

export function enrolStartHtml({ email = "", error = null } = {}) {
  return `<section class="auth-card" aria-labelledby="auth-title">
    <h1 id="auth-title">Set up your authenticator</h1>
    <p class="lede">You need the one-time set-up code your administrator gave you. You'll add GEPER to an authenticator app on your phone.</p>
    ${errorBox(error)}
    <form data-form="enrol-begin" novalidate>
      ${field("email", "Work email", { type: "email", autocomplete: "username", value: email })}
      ${field("password", "Password", { type: "password", autocomplete: "current-password" })}
      ${field("enrolment_code", "Set-up code from your administrator", { autocomplete: "off" })}
      <button type="submit" class="btn btn-primary">Continue</button>
      <a class="btn" href="#/">Back to sign in</a>
    </form>
  </section>`;
}

// The secret and backup codes are shown once and never kept by the console.
export function enrolCodeHtml({ secret = "", provisioning_uri = "", backup_codes = [], error = null } = {}) {
  const grouped = String(secret).replace(/(.{4})/g, "$1 ").trim();
  return `<section class="auth-card" aria-labelledby="auth-title">
    <h1 id="auth-title">Add GEPER to your authenticator app</h1>
    ${errorBox(error)}
    <ol class="steps">
      <li>In your authenticator app, choose to add an account by entering a key.</li>
      <li>Enter this key: <code class="secret" aria-label="Set-up key">${esc(grouped)}</code></li>
      <li>Type the 6-digit code the app shows below.</li>
    </ol>
    <details><summary>Set-up link for apps that accept one</summary><p class="mono wrap">${esc(provisioning_uri)}</p></details>
    <div class="backup">
      <h2>Your backup codes</h2>
      <p>Each code works once if you lose your phone. Store them somewhere safe now: this is the only time they are shown.</p>
      <ul class="codes">${backup_codes.map((c) => `<li><code>${esc(c)}</code></li>`).join("")}</ul>
    </div>
    <form data-form="enrol-complete" novalidate>
      ${field("totp_code", "Code from your authenticator app", { autocomplete: "one-time-code", inputmode: "numeric" })}
      ${field("new_password", "New password", { type: "password", autocomplete: "new-password", required: false, hint: "Needed if your administrator gave you a temporary password. Otherwise leave it empty." })}
      <button type="submit" class="btn btn-primary">Finish set-up and sign in</button>
    </form>
  </section>`;
}

export function passwordChangeHtml({ error = null } = {}) {
  return `<section class="auth-card" aria-labelledby="auth-title">
    <h1 id="auth-title">Choose a new password</h1>
    <p class="lede">You need a new password before you can continue.</p>
    ${errorBox(error)}
    <form data-form="password-change" novalidate>
      ${field("current_password", "Current password", { type: "password", autocomplete: "current-password" })}
      ${field("new_password", "New password", { type: "password", autocomplete: "new-password" })}
      ${field("confirm_password", "New password again", { type: "password", autocomplete: "new-password" })}
      <button type="submit" class="btn btn-primary">Save new password</button>
      <button type="button" class="btn" data-action="sign-out">Sign out</button>
    </form>
  </section>`;
}

export function passwordChangeBody(form) {
  const current = String(form.current_password || "");
  const next = String(form.new_password || "");
  if (!current || !next) return { error: "Fill in both passwords." };
  if (next !== String(form.confirm_password || "")) return { error: "The two new passwords don't match." };
  if (next === current) return { error: "Choose a password that is different from your current one." };
  return { body: { current_password: current, new_password: next } };
}

// Shown before sign-in when the server says this address is outside the hospital's allowed networks.
export function networkBlockedHtml(code = "outside_hospital_network") {
  const notSetUp = code === "hospital_network_not_configured";
  return `<section class="auth-card" aria-labelledby="auth-title">
    <h1 id="auth-title">Hospital network only</h1>
    <p class="lede">${notSetUp
      ? "The hospital network has not been set up for this console yet. Your administrator sets it up, with help from GEPER Labs support at support@geper.in."
      : "The staff console only works on a hospital workstation connected to the hospital network. Open it from a workstation inside the hospital."}</p>
  </section>`;
}
