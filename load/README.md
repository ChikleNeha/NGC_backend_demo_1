# Load tests (spec 17.3)

Run against a local non-production instance using the FakeProvider and fake SMS/email
adapters. Install k6 separately; no k6 binary or paid model is required to run the normal
test suite.

```powershell
$env:BASE_URL = "http://localhost:8000"
$env:CITIZEN_TOKEN = "<seeded citizen bearer token>"
$env:STAFF_TOKEN = "<seeded officer/admin bearer token>"
k6 run load/k6/tracking.js
k6 run load/k6/submission.js
k6 run load/k6/cluster_map.js
k6 run load/k6/otp_abuse.js
k6 run load/k6/mixed.js
k6 run load/k6/spike.js
k6 run load/k6/soak.js
```

Report p95 latency, error rate, maximum steady request rate, hardware and what broke first.
Do not compare against the proposed targets in spec 15.4 as if they were measured results.
