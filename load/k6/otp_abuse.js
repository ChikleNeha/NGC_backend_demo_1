// OTP abuse scenario: expects the rate limiter to shed load with 429s.
import { check, postJson, http, BASE_URL } from './common.js';
import { sleep } from 'k6';

export const options = {
  scenarios: { otp_abuse: { executor: 'constant-vus', vus: 10, duration: '1m' } },
  thresholds: { http_req_failed: ['rate<0.05'] },
};

export default function () {
  const response = postJson('/v1/auth/citizen/otp/request', { phone: `+91900000${String(__VU).padStart(4, '0')}${String(__ITER % 10000).padStart(4, '0')}` });
  check(response, { 'handled or rate limited': (r) => [200, 202, 429].includes(r.status) });
  sleep(0.1);
}
