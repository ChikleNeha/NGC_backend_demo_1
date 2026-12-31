// Write-heavy intake/submission scenario. Needs CITIZEN_TOKEN.
import { check, postJson, http, auth, BASE_URL, uuid } from './common.js';
import { sleep } from 'k6';

export const options = {
  scenarios: { submission: { executor: 'constant-arrival-rate', rate: 5, timeUnit: '1s', duration: '2m', preAllocatedVUs: 10 } },
  thresholds: { http_req_failed: ['rate<0.01'], http_req_duration: ['p(95)<800'] },
};

export default function () {
  const token = __ENV.CITIZEN_TOKEN;
  if (!token) return;
  const key = uuid();
  const started = http.post(
    `${BASE_URL}/v1/intake/sessions`,
    JSON.stringify({ language: 'en', filed_for_other: false }),
    { headers: { 'Content-Type': 'application/json', ...auth(token), 'Idempotency-Key': key } },
  );
  if (!check(started, { 'session created': (r) => r.status === 201 || r.status === 200 })) return;
  const sessionId = started.json('session_id');
  http.patch(
    `${BASE_URL}/v1/intake/sessions/${sessionId}`,
    JSON.stringify({ description: 'Load test water leakage near ward office', taluka: 'Hingna', locality: 'Ward 4' }),
    { headers: { 'Content-Type': 'application/json', ...auth(token) } },
  );
  const submitted = postJson(
    `/v1/intake/sessions/${sessionId}/submit`,
    { client_submission_id: key },
    token,
    { 'Idempotency-Key': uuid() },
  );
  check(submitted, { 'submitted': (r) => r.status === 200 || r.status === 201 || r.status === 429 });
  sleep(0.2);
}
