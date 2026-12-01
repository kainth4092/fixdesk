"use client";

let _csrfToken = "";

export function setCsrfToken(token) {
  _csrfToken = typeof token === "string" ? token : "";
}

export function getCsrfToken() {
  return _csrfToken;
}

/**
 * Wrapper around fetch that always includes session cookies and attaches X-CSRF-Token
 * on state-changing requests.
 */
export async function authFetch(url, options = {}) {
  const method = String(options.method || "GET").toUpperCase();
  const headers = new Headers(options.headers || {});
  if (method !== "GET" && method !== "HEAD" && _csrfToken && !headers.has("X-CSRF-Token")) {
    headers.set("X-CSRF-Token", _csrfToken);
  }
  return fetch(url, {
    ...options,
    headers,
    credentials: "include",
  });
}
