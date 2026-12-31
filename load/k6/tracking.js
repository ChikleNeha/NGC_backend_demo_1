// Read-heavy tracking scenario: public reference, knowledge and complaint reads.
import { check, getOk, http, auth, BASE_URL } from './common.js';
import { sleep } from 'k6';

export const options = {
  scenarios: { tracking: { executor: 'constant-vus', vus: 20, duration: '2m' } },
  thresholds: { http_req_failed: ['rate<0.01'], http_req_duration: ['p(95)<300'] },
};

export default function () {
  getOk('/v1/reference/categories');
  getOk('/v1/reference/localities');
  getOk('/v1/knowledge/search?q=water');
  if (__ENV.CITIZEN_TOKEN) {
    const response = http.get(`${BASE_URL}/v1/me/complaints`, {
      headers: auth(__ENV.CITIZEN_TOKEN),
    });
    check(response, { 'tracking read ok': (r) => r.status === 200 });
  }
  sleep(0.5);
}
