// lib/authFetch.ts
//
// Silent access-token refresh. The access JWT lives in a short-lived httpOnly
// cookie, and the app makes raw fetch() calls from dozens of places, so rather
// than threading retry logic through each one we wrap window.fetch once: any
// API request that comes back 401 triggers a single shared POST /auth/refresh/
// (which rotates both cookies), then the original request is retried.
import { API_URL } from 'lib/api';
import { getCsrfHeaders } from 'lib/csrf';

let installed = false;
let refreshInFlight: Promise<boolean> | null = null;

function requestUrl(input: RequestInfo | URL): string {
  if (typeof input === 'string') return input;
  if (input instanceof URL) return input.href;
  return input.url;
}

function shouldIntercept(url: string): boolean {
  if (!url.startsWith(API_URL)) return false;
  // Never retry the auth endpoints themselves (login/refresh/logout/csrf):
  // a 401 there is the real answer, and retrying refresh would loop.
  return !url.slice(API_URL.length).startsWith('/auth/');
}

export function installAuthFetch() {
  if (installed || typeof window === 'undefined') return;
  installed = true;

  const nativeFetch = window.fetch.bind(window);

  // One refresh at a time: concurrent 401s (a page firing several requests
  // at once) all wait on the same call. With BLACKLIST_AFTER_ROTATION on,
  // parallel refreshes would blacklist each other's tokens.
  const refresh = () => {
    refreshInFlight ??= nativeFetch(`${API_URL}/auth/refresh/`, {
      method: 'POST',
      credentials: 'include',
      headers: { 'Content-Type': 'application/json', ...getCsrfHeaders() },
    })
      .then((res) => res.ok)
      .catch(() => false)
      .finally(() => {
        refreshInFlight = null;
      });
    return refreshInFlight;
  };

  window.fetch = async (input: RequestInfo | URL, init?: RequestInit) => {
    if (!shouldIntercept(requestUrl(input))) return nativeFetch(input, init);

    // A Request body can only be read once, so keep a copy for the retry.
    const retryInput = input instanceof Request ? input.clone() : input;
    const res = await nativeFetch(input, init);
    if (res.status !== 401) return res;

    // Retry even if this tab's refresh failed: another tab may have just
    // rotated the cookies, in which case the retry picks up the new ones.
    // On a real logout this costs one extra 401.
    await refresh();
    return nativeFetch(retryInput, init);
  };
}
