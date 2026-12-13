// Same-origin JSON client for the GEPER platform API (/platform/...).
// The operator session lives in the httponly __Host-platform_session cookie, so nothing here touches
// credentials: fetch only sends same-origin cookies. The browser adds a matching Origin header to
// same-origin POSTs, which the server's origin guard requires.

export class ApiError extends Error {
  constructor(status, code, message, body) {
    super(message || code || `HTTP ${status}`);
    this.name = "ApiError";
    this.status = status;
    this.code = code || null;
    this.body = body === undefined ? null : body;
  }
}

// The platform answers {detail: "<code>"} for coded refusals, {detail: "<sentence>"} for the generic
// sign-in refusal and throttling, and {detail: [...]} for a malformed body.
export function parseError(status, body) {
  const detail = body && typeof body === "object" ? body.detail : undefined;
  let code = null;
  if (typeof detail === "string" && /^[a-z][a-z0-9_]*$/.test(detail)) code = detail;
  else if (detail && typeof detail === "object" && !Array.isArray(detail) && typeof detail.code === "string") code = detail.code;
  else if (Array.isArray(detail)) code = "validation_failed";
  if (body && typeof body === "object" && typeof body.code === "string") code = body.code;
  return new ApiError(status, code, friendlyMessage(status, code), body);
}

export const CODE_MESSAGES = Object.freeze({
  support_ticket_closed: "This ticket is closed, so it can't take a reply. Reopen it by changing its status first.",
  support_status_unchanged: "The ticket already has that status.",
  support_assignment_unchanged: "The ticket is already assigned that way.",
  invalid_support_status: "Choose one of the listed statuses.",
  invalid_support_reply: "Write a reply before you send it. A reply can be up to 10,000 characters.",
  invalid_assignee: "That person can't be assigned. Choose an active GEPER operator.",
  second_factor_enrolment_required: "Your account has no authenticator app yet. Finish activating your account first.",
  forbidden_origin: "This page is not on the same address as the platform API, so the request was refused.",
  service_unavailable: "The platform is not available right now. Try again shortly.",
  validation_failed: "Some of what you entered is not in the expected form. Check it and try again.",
  network_error: "Couldn't reach the server. Check the connection.",
});

export function friendlyMessage(status, code) {
  if (code && CODE_MESSAGES[code]) return CODE_MESSAGES[code];
  if (status === 401) return "Your session has ended. Sign in again.";
  if (status === 403) return "You are not allowed to do this.";
  if (status === 404) return "That ticket was not found.";
  if (status === 409) return "This conflicts with the ticket's current state. Reload it and try again.";
  if (status === 422) return CODE_MESSAGES.validation_failed;
  if (status === 429) return "Too many attempts. Wait a minute and try again.";
  if (status >= 500) return "The server had a problem. Try again shortly.";
  return `Request failed (${status}).`;
}

// One sentence for a failed sign-in. It never says which of the three values was wrong.
export function signInMessage(e) {
  if (e instanceof ApiError) {
    if (e.status === 401 || e.status === 422) return "Those details did not work. Check your email, password and authenticator code, then try again.";
    return e.message;
  }
  return "Something went wrong. Try again.";
}

export const LOGIN_PATH = "/platform/auth/login";
export const ME_PATH = "/platform/auth/me";
export const LOGOUT_PATH = "/platform/auth/logout";
// A 401 on these is an answer, not a lapsed session, so it does not send the page to sign-in.
export const QUIET_PATHS = Object.freeze([LOGIN_PATH, ME_PATH, LOGOUT_PATH]);

export function createClient({ base = "", fetchImpl = globalThis.fetch, onUnauthorised } = {}) {
  async function request(method, path, { body } = {}) {
    const init = {
      method,
      credentials: "same-origin",
      cache: "no-store",
      headers: { Accept: "application/json" },
    };
    if (body !== undefined) {
      init.headers["Content-Type"] = "application/json";
      init.body = JSON.stringify(body);
    }
    let res;
    try {
      res = await fetchImpl(base + path, init);
    } catch {
      throw new ApiError(0, "network_error", CODE_MESSAGES.network_error);
    }
    if (res.status === 204) return null;
    let data = null;
    const text = await res.text();
    if (text) {
      try { data = JSON.parse(text); } catch { data = null; }
    }
    if (!res.ok) {
      const err = parseError(res.status, data);
      if (res.status === 401 && typeof onUnauthorised === "function" && !QUIET_PATHS.includes(path)) onUnauthorised(err);
      throw err;
    }
    return data;
  }
  return {
    request,
    get: (p) => request("GET", p),
    post: (p, body) => request("POST", p, { body: body === undefined ? {} : body }),
  };
}
