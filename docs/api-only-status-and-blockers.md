# API-only cost load: status and blockers (paused)

Branch `feature/api-only-reader-ingestion`. Work is paused; the test deployment
(`meghkoshaai-manual-1`, resource group `rg-meghkoshaai-manual-1`) was deleted.
Read [api-only-deployment.md](api-only-deployment.md) for the design and
[api-only-feasibility.md](api-only-feasibility.md) for the reasoning.

## What is built and verified

| Area | State |
| --- | --- |
| Manual service-principal step in Admin, secret in private Key Vault | Done, verified live |
| Access probe (sign-in, subscription read, Cost Management query, Resource Graph) | Done, verified live; each check shown in the status |
| Cost Details to FOCUS 1.2 converter, parsed by the existing dashboard code | Done, unit-tested with a real MCA report sample |
| Durable runs and per-day state, resume, cancel, daily refresh, 90-day sliding window, retention | Done, covered by an end-to-end test on local PostgreSQL |
| First-load status UI (steps, counters, ETA, failed days, real Azure error) | Done, frontend tests pass |
| Private storage writes by the worker, private endpoints kept | Done, verified live |
| Download from Microsoft's report storage from inside the private network | Verified live (DNS resolves, no fallback needed) |

Tests: 50+ focused Python tests and 257 frontend tests pass. Failures in
`test_packaging.py`, `test_staged_delivery.py` and about 220 others are identical on
the untouched `feature/manual-focus-service-principal` baseline.

## Blockers

### 1. Cost Details report generation is throttled, so the first load never completed (main blocker)

- On the test subscription (MCA-style internal subscription, about 180 rows a day, 147
  resources) one idle one-day report took **23 s**, but inside the load each report took
  **4-8 minutes** and only about 4 of 90 days finished in 19 minutes.
- A manual extra request during the load returned `429 Too Many Requests`, so the limit
  is on report generation for the scope, not on the number of rows.
- A later load attempt failed in the access check: the Cost Management **query** API
  returned 429 six times in a row, because the earlier cancelled run's reports were
  still being generated on the same scope. The first-load run then failed with
  `cost_throttled`.
- Mitigations already pushed: adaptive multi-day reports (2-day first report, then
  about 1M rows per report, 1-31 days, split on failure), concurrency 1, 429 handling
  that waits on `Retry-After` for up to 30 minutes. **These were deployed (commit
  `83fb8eb`) but a full first load was never observed to completion**, so the real
  speed-up is unmeasured.
- Open questions: is the throttle per scope or per tenant? Does one month-sized report
  finish in a few minutes for this subscription? (A one-month timing test was started
  and not finished.) What is the generation time for a 30-40K-resource subscription?

### 2. Cancelled runs keep consuming Azure report capacity

Cancelling or replacing a run stops the application but not reports Azure already
started. Starting a new load right after can hit the same throttle. Needed: after a
cancel, wait for outstanding reports (or track the operation URLs and let them finish)
before issuing new requests. Not implemented.

### 3. Conditional Access (`AADSTS53003`)

Signing in as the service principal from the user's own machine was blocked by a
Conditional Access policy. From the hosted app it succeeded, so the hosting network was
not blocked in this tenant. A customer with a workload-identity policy needs a static
egress IP: `APP_ENABLE_NAT_EGRESS=true` adds a NAT gateway (written, compiled, **never
deployed or tested**).

### 4. Not implemented

- **Metrics through Azure Monitor `getBatch`** (50 resources per call) and Retail Prices
  filling. The old per-resource collectors remain, with the SQL cap, so utilization
  evidence will be slow or partial at 30-40K resources.
- **Single shared target per deployment.** Workspaces are still anonymous per browser
  (TTL set to 90 days); the daily refresh only runs while a workspace exists.
- Reservation and savings-plan purchase charges are not in `BilledCost` (only the
  amortized dataset is pulled); ListCost for reservation and Marketplace rows is 0.

### 5. Not load-tested

Nothing has run at 30-40K resources. Sizes, report times and the 1M-row chunk target
are estimates.

## Environment notes for the next session

- Billing types: the Cost Details API needs EA, MCA or an internal subscription;
  pay-as-you-go and Visual Studio subscriptions are not supported.
- The existing service principal file lives at
  `C:\Users\ssamadda\.meghkoshaai\sp-meghkoshaai-reader.json` (not in the repo). It still
  exists in Entra with Reader on the subscription; rotate or delete it when no longer
  needed.
- The environment was updated in place from the manual-focus deployment, so that
  deployment is gone as well. Redeploy with `scripts\deploy-end-to-end.ps1` (about 25-30
  minutes); the AI account was purged, but Key Vault `kv-tbk7p7wycok6u` has purge protection and stays soft-deleted until its retention ends, so use a new environment name or wait.
- The PostgreSQL server had been in the Stopped state when work resumed; it must be
  started before any deploy.

## Suggested next steps

1. Redeploy, then time one 7-day and one 31-day Cost Details report on an otherwise idle
   scope to pick the chunk size from data.
2. Add cancel-aware spacing between report requests (blocker 2).
3. Run the first load to completion and record the real duration and call counts.
4. Replace per-resource metrics with `getBatch`, then test on a large subscription.
5. Decide between per-browser workspaces and a single target per deployment.
