// Mixed read + tracking + staff + OTP load profile.
import { getOk, postJson, auth, http, BASE_URL, uuid } from './common.js';
import { sleep } from 'k6';

export const options = {
  scenarios: {
    readers: { executor: 'constant-vus', vus: 20, duration: '5m', exec: 'readers' },
    writers: { executor: 'ramping-arrival-rate', startRate: 1, timeUnit: '1s', preAllocatedVUs: 20, stages: [{ target: 5, duration: '1m' }, { target: 5, duration: '4m' }], exec: 'writers' },
  },
  thresholds: { http_req_failed: ['rate<0.01'] },
};

export function readers() {
  getOk('/v1/reference/categories');
  getOk('/v1/knowledge/search?q=water');
  if (__ENV.STAFF_TOKEN) getOk('/v1/staff/clusters', __ENV.STAFF_TOKEN);
  sleep(0.4);
}

export function writers() {
  postJson('/v1/auth/citizen/otp/request', { phone: `+9198${String(__VU).padStart(8, '0')}` });
  if (__ENV.CITIZEN_TOKEN) {
    http.get(`${BASE_URL}/v1/me/complaints`, { headers: auth(__ENV.CITIZEN_TOKEN) });
  }
  sleep(0.2);
}

export function handleSummary(data) {
  return { 'load-results/mixed-summary.json': JSON.stringify(data) };
}

// Keep uuid imported for scenarios extending this profile.
export const _uuid = uuid;
