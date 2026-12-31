// Spike profile: rapid ramp to 100 VUs and back down.
import { getOk } from './common.js';
import { sleep } from 'k6';

export const options = {
  scenarios: {
    spike: {
      executor: 'ramping-vus',
      startVUs: 1,
      stages: [
        { target: 100, duration: '30s' },
        { target: 100, duration: '1m' },
        { target: 10, duration: '30s' },
        { target: 10, duration: '1m' },
      ],
    },
  },
  thresholds: { http_req_failed: ['rate<0.02'] },
};

export default function () {
  getOk('/v1/reference/categories');
  getOk('/readyz');
  sleep(0.2);
}
