// Cluster map scenario. Needs STAFF_TOKEN (officer or admin).
import { check, getOk, http, auth, BASE_URL } from './common.js';
import { sleep } from 'k6';

export const options = {
  scenarios: { cluster_map: { executor: 'constant-vus', vus: 10, duration: '2m' } },
  thresholds: { http_req_failed: ['rate<0.01'], http_req_duration: ['p(95)<300'] },
};

export default function () {
  getOk('/v1/staff/clusters', __ENV.STAFF_TOKEN || '');
  if (__ENV.STAFF_TOKEN) {
    const response = http.get(`${BASE_URL}/v1/staff/hotspots/proposals`, {
      headers: auth(__ENV.STAFF_TOKEN),
    });
    check(response, { 'hotspots ok': (r) => r.status === 200 });
  }
  sleep(0.5);
}
