// The one way the page talks to SOMA's server. Every error becomes an ApiError
// with a readable message and, when the server gives one, a stable `code`.

export class ApiError extends Error {
  constructor(message, { status = 0, code = null, details = {} } = {}) {
    super(message);
    this.status = status;
    this.code = code;
    this.details = details;
  }
}

const OFFLINE = "SOMA's server is not answering. Check that soma_web.py is still running, then try again.";
const resetListeners = new Set();

export function onSessionReset(listener) {
  resetListeners.add(listener);
  return () => resetListeners.delete(listener);
}

function noticeReset(headers) {
  const flag = typeof headers.get === 'function' ? headers.get('x-soma-session') : null;
  if (flag === 'new') resetListeners.forEach((fn) => fn());
}

async function readBody(response) {
  const type = response.headers.get('content-type') || '';
  if (type.includes('application/json')) {
    try { return await response.json(); } catch { return null; }
  }
  return response.text();
}

function failure(status, data) {
  const detail = data && typeof data === 'object' ? data.detail : null;
  return new ApiError(detail || `SOMA's server answered ${status}.`, {
    status, code: data && data.code, details: data && typeof data === 'object' ? data : {},
  });
}

async function send(method, path, { json, body, headers = {}, signal } = {}) {
  const init = { method, credentials: 'same-origin', signal, headers: { Accept: 'application/json', ...headers } };
  if (method !== 'GET') init.headers['X-SOMA'] = '1';
  if (json !== undefined) {
    init.headers['Content-Type'] = 'application/json';
    init.body = JSON.stringify(json);
  } else if (body !== undefined) {
    init.body = body;
  }
  let response;
  try {
    response = await fetch(path, init);
  } catch (error) {
    if (error.name === 'AbortError') throw error;
    throw new ApiError(OFFLINE, { code: 'offline' });
  }
  noticeReset(response.headers);
  return response;
}

async function request(method, path, options) {
  const response = await send(method, path, options);
  const data = await readBody(response);
  if (!response.ok) throw failure(response.status, data);
  return data;
}

// Streams server-sent events from a POST. Calls onEvent for each JSON event.
async function stream(path, json, onEvent, { signal } = {}) {
  const response = await send('POST', path, { json, signal, headers: { Accept: 'text/event-stream' } });
  if (!response.ok) throw failure(response.status, await readBody(response));
  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = '';
  for (;;) {
    const { value, done } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });
    let end;
    while ((end = buffer.indexOf('\n\n')) >= 0) {
      const block = buffer.slice(0, end);
      buffer = buffer.slice(end + 2);
      const data = block.split('\n').filter((l) => l.startsWith('data:')).map((l) => l.slice(5).trimStart()).join('\n');
      if (data) onEvent(JSON.parse(data));
    }
  }
}

// Sends a file as the raw body, with upload progress (fetch cannot report it).
function upload(path, file, { onProgress, query = '' } = {}) {
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    xhr.open('POST', path + query);
    xhr.withCredentials = true;
    xhr.setRequestHeader('X-SOMA', '1');
    xhr.setRequestHeader('X-File-Name', encodeURIComponent(file.name));
    xhr.setRequestHeader('Content-Type', 'application/octet-stream');
    xhr.setRequestHeader('Accept', 'application/json');
    if (onProgress) xhr.upload.onprogress = (e) => e.lengthComputable && onProgress(e.loaded / e.total);
    xhr.onerror = () => reject(new ApiError(OFFLINE, { code: 'offline' }));
    xhr.onload = () => {
      noticeReset({ get: (name) => xhr.getResponseHeader(name) });
      let data = null;
      try { data = JSON.parse(xhr.responseText); } catch { /* not JSON */ }
      if (xhr.status >= 200 && xhr.status < 300) resolve(data);
      else reject(failure(xhr.status, data));
    };
    xhr.send(file);
  });
}

export const api = {
  get: (path, options) => request('GET', path, options),
  post: (path, json = {}, options) => request('POST', path, { ...options, json }),
  put: (path, json = {}, options) => request('PUT', path, { ...options, json }),
  patch: (path, json = {}, options) => request('PATCH', path, { ...options, json }),
  del: (path, options) => request('DELETE', path, options),
  stream,
  upload,
};
