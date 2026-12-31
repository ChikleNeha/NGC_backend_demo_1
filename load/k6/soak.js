// One-hour soak with a steady mixed read load.
import { getOk, auth, http, BASE_URL } from './common.js';
import { sleep } from 'k6';

export const options = {
  scenarios: { soak: { executor: 'constant-vus', vus: 15, duration: '1h' } },
  thresholds: { http_req_failed: ['rate<0.01'], http_req_duration: ['p(95)<500'] },
};

export default function () {
  getOk('/v1/reference/categories');
  getOk('/v1/knowledge/search?q=water');
  if (__ENV.CITIZEN_TOKEN) {
    http.get(`${BASE_URL}/v1/me/complaints`, { headers: auth(__ENV.CITIZEN_TOKEN) });
  }
  sleep(1);
}
