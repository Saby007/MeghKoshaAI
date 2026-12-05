# API-only cost load: deploy and operate

This branch (`feature/api-only-reader-ingestion`) builds the dashboard from the
Azure Cost Management API with a **Reader service principal you create yourself**.
No FOCUS export or file is needed. Uploading a FOCUS report still works as a
fallback (Admin, "Alternative: upload a FOCUS report instead").

For the reasoning, limits and sizing behind the design, read
[api-only-feasibility.md](api-only-feasibility.md).

## How it works

1. **You configure access manually** in Admin: the subscription ID and the
   service principal's client ID and secret (tenant is detected when blank). The
   secret goes to the private Key Vault; the browser never gets it back.
2. **You start the first load.** A background worker signs in as the service
   principal, checks access, then requests the amortized **Cost Details** report
   in adaptive date ranges (newest first), converts each day to the FOCUS 1.2
   shape the dashboard already reads, and caches it in private Blob Storage.
   A 2-day first report measures how many rows a day holds; later reports then
   cover as many days as fit in about 1 million rows (1 to 31 days). Cost Details
   throttles report requests per scope, so a few large reports are much faster than
   one report per day. A report that fails is split into smaller ranges, down to a
   single day, so one bad day cannot block the rest.
3. **The dashboard builds from that data** with the existing report pipeline,
   including inventory, Advisor and recommendations read with the same service
   principal.
4. **Daily refresh** re-pulls the newest days and slides the window forward.

The data window is the last **90 days ending yesterday** (7-395 selectable). The
most recent 3 days are *provisional*: Azure finalizes charges over several days,
so those days are re-pulled until they settle and are left out of anomaly
detection. Nothing older than the window is kept.

## Prerequisites

Same as the [manual FOCUS deployment guide](manual-focus-deployment.md), plus a
target subscription whose billing type supports the Cost Details API (Enterprise
Agreement, Microsoft Customer Agreement, or a Microsoft-internal subscription;
verified on one internal subscription, where a one-day report completed in 23
seconds). Pay-as-you-go and Visual Studio subscriptions are not supported by this
API.

### Create the Reader service principal (manual step)

```powershell
az login --tenant <target-tenant-id>
az ad sp create-for-rbac --name sp-meghkoshaai-reader --role Reader `
    --scopes /subscriptions/<target-subscription-id> --years 1
```

Keep the printed `appId` and `password` safe. Reader is the only role needed.
Two things outside the application can still block it, and the load reports each
one by name:

- **Cost visibility** must be enabled for subscription users (EA: *Account owners
  can view charges*; MCA: the billing profile's *Azure charges* policy).
- **Conditional Access for workload identities** can block sign-in from the
  hosting network (error `AADSTS53003`). Deploy with `APP_ENABLE_NAT_EGRESS=true`
  to give the app one static outbound IP, then allow that address in the policy.
  The address is the `EGRESS_PUBLIC_IP` deployment output.

## Deploy

Follow the manual FOCUS guide for a new environment. To update an environment
created from the previous branch, check out this branch and run:

```powershell
azd env set APP_WORKSPACE_TTL_DAYS 90
.\scripts\deploy-end-to-end.ps1 -EnvironmentName <env> -SubscriptionId <hosting-subscription> `
    -Location centralindia -FoundryLocation eastus2 -ApproveApplicationUpdate
```

What this branch adds to the infrastructure:

| Change | Why |
| --- | --- |
| Worker identity can write to the private `focus-uploads` container | Caches each loaded day under `sync/` |
| `ASSESSMENT_EXPANDED_BYTES` 32 GiB, `ASSESSMENT_TIMEOUT_SECONDS` 4 h | A 90-day load for a large subscription is millions of rows |
| `SYNC_TIMEOUT_SECONDS` 8 h, `SYNC_REPORT_CONCURRENCY` 1, `SYNC_CHUNK_TARGET_ROWS` 1,000,000, `SYNC_PROVISIONAL_DAYS` 3, `SYNC_AUTO_REFRESH_HOURS` 24 | Load limits and cadence; set them with `APP_ASSESSMENT_LIMITS` (`syncTimeoutSeconds`, `syncConcurrency`, `syncChunkRows`, `syncProvisionalDays`, `syncAutoRefreshHours`) |
| Optional NAT gateway (`APP_ENABLE_NAT_EGRESS`, off by default) | Static egress IP for Conditional Access |

`APP_WORKSPACE_TTL_DAYS` matters: the daily refresh runs only while the
browser workspace exists (7 days by default, 90 maximum).

## Use it

1. Open the app, then **Admin**.
2. **Section 1:** enter the subscription ID, tick *Use a read-only service principal*,
   enter the client ID and secret, and save. The app signs in and reads the
   subscription to verify the grant.
3. **Section 2:** choose the history length and select **Start first load**.
4. Watch the status. When it reaches **Ready**, the dashboard opens with the data.

### What the status shows

| Step | Meaning |
| --- | --- |
| Access check | Sign-in, subscription read, Cost Management API and inventory probes, each shown as OK or the real Azure error |
| Cost data | Days loaded out of the window, rows, compressed bytes downloaded, API calls, throttled calls retried, elapsed time and an estimate of what is left |
| Verify and prepare | Daily totals are compared with the Cost Management query API; days that differ are counted |
| Build dashboard | The existing report build runs (cost rows, inventory, Advisor, recommendations) |

You can close the page; the load continues and the status is there when you come
back. **Cancel load** stops it. After a failure, **Resume load** retries only the
days that did not load; days already loaded are not requested again.

### Errors you can get

| Code | What to do |
| --- | --- |
| `authentication_failed` | The message includes Azure's `AADSTS` code. Check the credentials; for `AADSTS53003` a Conditional Access policy is blocking the principal |
| `subscription_unreadable` | The principal lacks Reader on that subscription |
| `cost_forbidden` | Reader is present but cost data is hidden: enable cost visibility for subscription users |
| `cost_*` (other) | Azure rejected the cost request; the message carries Azure's reason (for example an unsupported billing type) |
| `incomplete` | Some days failed after retries; select **Resume load** |
| `repeated_failures` | Five days in a row failed; the message shows the last error |
| `no_cost_data` | Azure returned no charges for the window |
| `build_failed` | The dashboard build stopped, for example on a capacity limit; the message says which |

## Data semantics

- **Cost basis** is the amortized `EffectiveCost`, converted with Microsoft's
  published Cost Details to FOCUS mapping. Totals match the Cost Management query
  API per day (the cross-check step shows the count).
- **Not in the data yet:** reservation and savings-plan *purchase* charges in
  `BilledCost`, and list prices for reservation or Marketplace rows (shown as 0,
  not estimated). `EffectiveCost`, which drives the dashboard, is complete.
- **Missing days** are never shown as zero spend.
- **Daily refresh:** re-pulls days that are not yet final, adds the new day and
  drops the oldest, then rebuilds the dashboard.

## Known limits

- Utilization metrics and per-resource checks still use the previous per-resource
  collectors, which will be slow for tens of thousands of resources. Moving them to
  the Azure Monitor batch API is the next planned step.
- Each browser has its own workspace and therefore its own load. A single shared
  target per deployment is not implemented.
- Not load-tested at 30,000-40,000 resources. Report generation time grows with
  rows; the chunk size shrinks automatically for dense days. On the one internal
  subscription tested, many small one-day reports were throttled to 4-8 minutes
  each, which is why reports are now requested in ranges. Throttled calls honour
  the `Retry-After` header and keep waiting for up to 30 minutes before the load
  stops with `cost_throttled`; **Resume** continues from the days already stored.
