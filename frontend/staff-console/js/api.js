// Same-origin JSON client for the GEPER clinical API.
// The session lives in an httponly __Host- cookie, so nothing here touches
// credentials: we only ask fetch to send same-origin cookies. The server's
// origin guard refuses cross-origin writes, which is why the console must be
// served from the same host as the API.

export class ApiError extends Error {
  constructor(status, code, message, body) {
    super(message || code || `HTTP ${status}`);
    this.name = "ApiError";
    this.status = status;
    this.code = code || null;
    this.body = body === undefined ? null : body;
  }
}

// FastAPI errors arrive as {detail: "..."} or {detail: {code, message, ...}}
// or {detail: [validation errors]}. Normalise to a code and a sentence.
export function parseError(status, body) {
  const detail = body && typeof body === "object" ? body.detail : undefined;
  let code = null;
  let message = null;
  if (detail && typeof detail === "object" && !Array.isArray(detail)) {
    code = typeof detail.code === "string" ? detail.code : null;
    message = typeof detail.message === "string" ? detail.message : null;
  } else if (typeof detail === "string") {
    // Several routes use the bare code as the detail string.
    if (/^[a-z][a-z0-9_]*$/.test(detail)) code = detail;
    else message = detail;
  } else if (Array.isArray(detail)) {
    code = "validation_failed";
    message = detail
      .map((d) => (d && d.msg ? `${Array.isArray(d.loc) ? d.loc.filter((x) => x !== "body").join(".") + ": " : ""}${d.msg}` : ""))
      .filter(Boolean)
      .join("; ");
  }
  // A coded error ({detail: sentence, code}) names its code beside the detail; that code wins.
  if (body && typeof body === "object" && typeof body.code === "string") code = body.code;
  return new ApiError(status, code, message || friendlyMessage(status, code), body);
}

const CODE_MESSAGES = Object.freeze({
  password_change_required: "You need to set a new password before you continue.",
  second_factor_enrolment_required: "Set up your authenticator app to finish signing in.",
  organisation_choice_required: "Choose which hospital you are signing in to.",
  outside_hospital_network: "This is only available on the hospital network.",
  hospital_network_not_configured: "The hospital network has not been set up yet. Ask your administrator or GEPER Labs support.",
  step_up_required: "Enter a fresh code from your authenticator app to confirm this change.",
  forbidden_origin: "This page is not on the same address as the API, so the request was refused.",
  review_changed: "The report changed while you were reading it. Reload it before you approve.",
  panel_not_recorded: "The ordered gene panel is not recorded for this report, so it can't be approved.",
  final_artifact_not_ready: "The signed report files are not ready yet.",
  report_retracted: "This report has been retracted.",
  signing_identity_incomplete: "Your signing details (name, registration) are incomplete. An administrator needs to finish them.",
  final_report_render_failed: "The report files could not be produced. Try again, and tell an administrator if it keeps failing.",
  final_report_renderer_unavailable: "The report renderer is not available right now.",
  final_artifact_store_unavailable: "Report storage is not available right now.",
});

export function friendlyMessage(status, code) {
  if (code && CODE_MESSAGES[code]) return CODE_MESSAGES[code];
  if (status === 401) return "Your session has ended. Sign in again.";
  if (status === 403) return "Your role does not allow this.";
  if (status === 404) return "Not found, or not in your hospital.";
  if (status === 409) return "This conflicts with the record's current state. Reload and try again.";
  if (status === 429) return "Too many attempts. Wait a minute and try again.";
  if (status >= 500) return "The server had a problem. Try again shortly.";
  return `Request failed (${status}).`;
}

export function createClient({ base = "", fetchImpl = globalThis.fetch, onUnauthorised } = {}) {
  async function request(method, path, { body, headers } = {}) {
    const init = {
      method,
      credentials: "same-origin",
      cache: "no-store",
      headers: { Accept: "application/json", ...(headers || {}) },
    };
    if (body !== undefined) {
      init.headers["Content-Type"] = "application/json";
      init.body = JSON.stringify(body);
    }
    let res;
    try {
      res = await fetchImpl(base + path, init);
    } catch (e) {
      throw new ApiError(0, "network_error", "Couldn't reach the server. Check the connection.");
    }
    if (res.status === 204) return null;
    let data = null;
    const text = await res.text();
    if (text) {
      try { data = JSON.parse(text); } catch { data = null; }
    }
    if (!res.ok) {
      const err = parseError(res.status, data);
      if (res.status === 401 && typeof onUnauthorised === "function" && !path.startsWith("/auth/login")) onUnauthorised(err);
      throw err;
    }
    return data;
  }
  return {
    request,
    get: (p, o) => request("GET", p, o),
    post: (p, body, o) => request("POST", p, { ...(o || {}), body: body === undefined ? {} : body }),
    put: (p, body, o) => request("PUT", p, { ...(o || {}), body }),
    patch: (p, body, o) => request("PATCH", p, { ...(o || {}), body }),
  };
}
