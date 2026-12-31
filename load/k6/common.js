// Shared helpers for the k6 load scenarios (spec 17.3).
// Env: BASE_URL (default http://localhost:8000), CITIZEN_TOKEN, STAFF_TOKEN,
// ADMIN_TOKEN. Run with `k6 run load/k6/<scenario>.js` against the FakeProvider.

import { check } from 'k6';
import http from 'k6/http';

export const BASE_URL = __ENV.BASE_URL || 'http://localhost:8000';

export function auth(token) {
  return token ? { Authorization: `Bearer ${token}` } : {};
}

export function jsonHeaders(token, extra = {}) {
  return { 'Content-Type': 'application/json', ...auth(token), ...extra };
}

export function getOk(path, token = '') {
  const response = http.get(`${BASE_URL}${path}`, { headers: auth(token) });
  check(response, { 'status is 2xx': (r) => r.status >= 200 && r.status < 300 });
  return response;
}

export function postJson(path, body, token = '', headers = {}) {
  return http.post(`${BASE_URL}${path}`, JSON.stringify(body), {
    headers: jsonHeaders(token, headers),
  });
}

export function uuid() {
  return 'xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx'.replace(/[xy]/g, (char) => {
    const value = Math.floor(Math.random() * 16);
    const digit = char === 'x' ? value : (value & 0x3) | 0x8;
    return digit.toString(16);
  });
}

export { check, http };
