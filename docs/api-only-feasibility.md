# API-only ingestion with a Reader service principal

Feasibility, limits, ingestion strategy and target architecture for rebuilding
MeghKoshaAI **without FOCUS or amortized cost files**, using only Azure APIs.

| | |
| --- | --- |
| Branch | `feature/api-only-reader-ingestion` |
| Baseline | `feature/manual-focus-service-principal` at `f9711f2` |
| Status | Design proposal. No application or infrastructure code has changed yet. |
| Target | One subscription, 30,000-40,000 resources, 6 months of history (up to 13) |
| Access | A customer-created service principal with the built-in **Reader** role only |
| Constraint | Keep the private-endpoint design for every hosting data service |

![API-only architecture](images/api-architecture.png)

## 1. Short answer

**Yes, it is possible.** Every report page, Admin and chat can be rebuilt from
Azure APIs alone. A Reader service principal (SP) is enough for every call the
design needs. Six months of cost data can be pulled and stored in the existing
private PostgreSQL server, with daily incremental refresh after the first load.

It works under these conditions. Phase 0 (section 14) checks them before any
build work starts:

1. **Billing agreement is EA or MCA.** Azure plan subscriptions bought through a
   CSP partner are MCA-based and should qualify once the partner enables cost
   visibility; confirm this in Phase 0. The Cost Details API isn't available for
   pay-as-you-go, MSDN or Visual Studio subscriptions. Classic CSP and Sponsorship
   offers aren't supported by Cost Management at all.
2. **Cost visibility is on for RBAC users.** EA needs *Account owners can view
   charges*. MCA needs the billing profile policy *Azure charges*. CSP needs the
   partner's cost visibility policy, and those customers see retail prices.
3. **The SP is registered in the target tenant** (single-tenant app) and has Reader
   on the subscription. Cost Management has limited cross-tenant support.
4. **Outbound HTTPS to Microsoft control-plane endpoints** leaves the hosting VNet
   from a **static NAT IP**. The customer can allow that IP if Conditional Access
   restricts service principal sign-ins. A Conditional Access block surfaces as
   `AADSTS53003`, the error seen in earlier testing.
5. **Realistic expectations.** The first 6-month load takes hours, not minutes.
   Utilization metrics only go back 93 days. Inventory history starts on the first
   sync day.

| Question | Answer |
| --- | --- |
| Can the whole project be rebuilt only with APIs? | Yes. Section 3 maps every page to an API source. |
| Can we fetch the latest data? | Yes. EA/MCA cost data lands 8-24 hours after usage and refreshes about every 4 hours. A daily pull is the recommended cadence. |
| Can we fetch the last 6 months? | Yes. The Cost Details API serves 13 months of history, one month or less per report. The design uses one-day reports. |
| Can it be stored in PostgreSQL? | Yes. About 2-7 GB after normalization for 6 months (section 6), well within the current 256 GiB server. Raw CSV isn't kept. |
| Is Reader enough? | For reading: yes (section 4). Reader can't create Cost Management Exports, so the design *pulls* data instead of having Azure push files. |
| Is it "all telemetry"? | It covers all control-plane telemetry Reader can see. It excludes guest OS counters that aren't sent to Azure Monitor, data-plane content (SQL DMVs, blob listings) and billing-account-only data (invoices, price sheet, account-wide commitment utilization). It also can't go further back than each source retains. |
| Do private endpoints still apply? | Yes. Hosting data services stay private. Calls to the target go out over TLS from a controlled egress IP. A Reader can't put the target's control-plane APIs behind a private endpoint (section 10). |
| Main risk | Volume. Microsoft positions the Cost Details API for small datasets and recommends Exports above about 2 GB (about 2 million rows) a month. Reader can't create Exports. Mitigation: one-day chunks, store-once, incremental refresh, measured in Phase 0. |

## 2. What the current branch depends on

Analysis of `feature/manual-focus-service-principal`:

- **18 report pages, Admin and chat.** All financial views come from an uploaded
  FOCUS 1.2 file. The parser requires 36 FOCUS columns
  ([focus_cost_reader.py](../api/services/focus_cost_reader.py)). `EffectiveCost`
  is the financial basis. `ListCost`, `ContractedCost` and the `CommitmentDiscount*`
  columns drive EA Pricing and Rate Optimization. *Cost by Hour* is daily cost
  divided by 24, so it never needed hourly data.
- **Live evidence already uses the Reader SP.** The SP-authenticated calls cover
  Resource Graph (33 KQL files in [api/kql](../api/kql)), Advisor, reservation and
  savings-plan recommendations, storage and AI ARM details, and Azure Monitor
  metrics. Two public feeds are called anonymously: the Retail Prices API and the
  ECB exchange-rate feed.
- **Chat** reads saved evidence from PostgreSQL, never live Azure data.

Parts that won't scale to 30,000-40,000 resources if reused unchanged:

| Area | Today | Problem at this scale |
| --- | --- | --- |
| Metrics | One `GET {resourceId}/providers/Microsoft.Insights/metrics` per resource, concurrency 4, 500 ms pacing | Network idle checks request **one UTC day per call** across the whole cost period. VM uptime requests one day per VM at `PT1M`. 10,000 VMs x 93 days is about 930,000 calls, which takes days. |
| SQL metrics | Capped at 100 resources per run | Partial evidence for larger SQL estates |
| Cost store | `cost_rows` + `cost_daily` (detail x day, one `amount`), no partitioning, full snapshot rebuilt per upload | A daily refresh would rewrite 6 months. There are no quantity, billed, list or meter columns for incremental pricing views. |
| ARM guard | Manual mode blocks Cost Management query and export paths | Must allow the read-only Query and Cost Details calls and keep blocking writes |
| Workspaces | Anonymous per-browser workspaces with a 7-day TTL | Scheduled syncs and a 6-month dataset per browser don't fit (decision D1) |

## 3. Feature-to-API map

| Dashboard area | Source today | API-only source | Reader | History available |
| --- | --- | --- | --- | --- |
| Executive Summary, Subscription Breakdown, History, Cost by Hour, Cost Anomalies, Cost by Tags/Application | FOCUS `EffectiveCost`, `BilledCost`, tags | Cost Details API (`AmortizedCost`) normalized into daily facts; Query API for reconciliation | Yes | 13 months |
| EA Pricing, Rate Optimization | FOCUS price and commitment columns + recommendation APIs | Cost Details price columns (`UnitPrice`, `PayGPrice`, `EffectivePrice`, `PricingModel`, `BenefitId`, `Term`); Query API for commitment purchases; reservation and savings plan recommendations; Retail Prices API for missing list prices | Yes | 13 months; recommendations are current |
| Savings Roadmap, Stale Resources, Compute, Storage, Network and AI Optimization, Governance & Risk, Advisor Reconciliation, Action Plan | Resource Graph, Advisor, ARM, per-resource metrics joined to FOCUS cost | Same sources; metrics move to `metrics:getBatch`; cost comes from the new facts | Yes | Inventory: current state (+14 days of changes); metrics: 93 days |
| Azure SQL Optimization | Metrics, capped at 100 resources | `metrics:getBatch`; no cap needed | Yes | 93 days |
| Forecast tile (optional, new) | None | Cost Management Forecast API | Yes | Future months |
| Chat | Evidence in PostgreSQL | Unchanged | n/a | n/a |

The Cost Details file uses the *actual/amortized* schema, not FOCUS. Microsoft
publishes the column mapping from that schema to FOCUS
([Convert Cost Management data to FOCUS](https://learn.microsoft.com/cloud-computing/finops/focus/convert)).
The normalizer applies it, so the report builder keeps its FOCUS-shaped inputs:

| FOCUS column the app uses | API-only derivation |
| --- | --- |
| `EffectiveCost` | Amortized `CostInBillingCurrency`; `0` for commitment purchases and refunds |
| `BilledCost` | `CostInBillingCurrency`; `0` for commitment-covered usage; plus purchase and refund rows from a filtered Query API (section 7.1) |
| `ListCost`, `ListUnitPrice` | EA: `PayGPrice` x quantity. MCA: `PaygCostInBillingCurrency`. Empty for reservation and Marketplace rows, so fill from the Retail Prices API by meter and label as estimated. |
| `ContractedCost`, `ContractedUnitPrice` | `UnitPrice` x quantity, adjusted for the pricing block size |
| `PricingCategory`, `CommitmentDiscount*` | `PricingModel`, `ChargeType`, `BenefitId`, `BenefitName`, `Term` |
| `ChargePeriodStart`, `ResourceId`, `ServiceName`, region, tags | `Date`, `ResourceId`, meter/service fields, `ResourceLocation`, `Tags` JSON |

## 4. What Reader can and can't do

Built-in Reader is `*/read`, with no data actions. Microsoft's Cost Management
role matrix lists Reader as **read-only for Cost Analysis, Forecast, Query and the
Cost Details API**, and read-only (no create) for Exports and Budgets.

| Data | Operation | Reader | Notes |
| --- | --- | --- | --- |
| Cost Details report | `POST .../generateCostDetailsReport`, poll status | Yes | EA/MCA only; not at management-group scope |
| Cost aggregates | `POST .../Microsoft.CostManagement/query` (`query/read`) | Yes | QPU-limited per tenant |
| Forecast | `forecast/read` | Yes | Optional tile |
| Savings plan recommendations | `Microsoft.CostManagement/benefitRecommendations/read` | Yes | Subscription scope supported |
| Reservation recommendations | `Microsoft.Consumption/reservationRecommendations/read` | Yes | Already used |
| Inventory, Advisor, policy | Resource Graph and Advisor reads | Yes | Results are RBAC-trimmed |
| Metrics (batch) | `Microsoft.Insights/metrics/read` on the **subscription** | Yes | Docs name Monitoring Reader; Reader has the same `*/read` |
| Activity log (optional) | `Microsoft.Insights/eventtypes/values/read` | Yes | 90 days |
| Create or run Exports | `exports/write`, `exports/action` | **No** | Needs Cost Management Contributor and storage rights |
| Invoices, price sheet, billing-account commitment utilization | Billing roles | **No** | Out of scope |
| SQL DMVs, blob listings, guest OS counters | Database login, data actions, agents | **No** | Not used today either |

## 5. Limits that shape the design

| Source | Published limit | Design response |
| --- | --- | --- |
| Cost Details API | 1 month or less per report; 13 months back; asynchronous with `Retry-After`; rate limited; reports refresh every 4 hours, so pull at most daily; CSV only, uncompressed; short-lived download link; Exports recommended above about 2 GB a month | One-day chunks, 1-2 in flight, download immediately, stream-parse, store once |
| Query API | Per **tenant**: 12 QPU per 10 s, 60 per minute, 600 per hour; 1 QPU per month of data; at most 2 group-by and 2 aggregation clauses; paged | Only for small aggregates: reconciliation, commitment purchases, a quick first summary. About 20 QPU a day. |
| ARM | Token bucket of 250 reads, refilling 25 per second, per SP per subscription per region; global limit 15x | Shared budget of 10 reads per second or less; honor `x-ms-ratelimit-remaining-*` and `Retry-After` |
| Storage resource provider | 800 management reads per 5 minutes per region | Pace `blobServices` reads, or use Resource Graph properties |
| Resource Graph | About 15 queries per 5 s per principal; 1,000 rows per page | About 40 pages for 40,000 resources; honor `x-ms-user-quota-*` headers |
| Azure Monitor metrics | 93-day retention; `getBatch` takes up to 50 IDs from the same subscription, region and type; HTTP 529 when throttled | Batch by (region, type); daily (`P1D`) aggregates; 93-day first run, then incremental |
| Cost data latency | EA/MCA 8-24 h; estimates update 6 times a day; period closes within about 72 h; usage can change until day 5 after period end; open month can be re-rated | Re-pull trailing days daily, the open month weekly, then freeze after a close window |
| History depth | Cost 13 months; metrics 93 days; activity log 90 days; Resource Graph changes 14 days | Label every window in the UI; history accumulates going forward |

## 6. Data volume and PostgreSQL sizing

Volume depends on how many cost-detail rows each resource produces a day: meters,
pricing models and tag variants. Phase 0 measures this from one real day. The
planning range below uses Microsoft's rule of thumb of about 1 GB per million
rows.

| Estimate (amortized dataset only) | 30,000 resources x 2 rows/day | 40,000 resources x 4 rows/day |
| --- | --- | --- |
| Rows per day | 60,000 | 160,000 |
| Rows for 6 months (183 days) | 11.0 million | 29.3 million |
| Raw CSV per one-day report | about 60 MB | about 160 MB |
| Raw CSV per month | about 1.8 GB | about 4.8 GB |
| Raw CSV for 6 months (downloaded, not kept) | about 11 GB | about 29 GB |
| PostgreSQL facts (about 160 B/row with indexes) | about 1.8 GB | about 4.7 GB |
| Rollups, metrics and inventory | about 1-2 GB | about 1-2 GB |
| 13-month total in PostgreSQL | about 5-6 GB | about 11-12 GB |

Storage isn't the constraint; the current server has 256 GiB with auto-grow. The
binding constraints are API time and bulk-load I/O. In the upper case one month
exceeds 2 GB, which is where Microsoft would point to Exports. Daily chunking keeps
each file at roughly 60-160 MB.

Backfill time can't be calculated from documentation, because report generation
time isn't published; it scales with data size. **Planning assumption:** 2-5
minutes per one-day report with 2 in flight. On that basis 183 days take about
3-8 hours. Newest-first loading makes the latest month usable after about 0.5-1.5
hours. Phase 0 replaces these numbers with measurements.

## 7. Ingestion strategy

![API-only ingestion flow](images/api-ingestion-flow.png)

### 7.1 Cost pipeline: one-day chunks

1. **Request.** `POST generateCostDetailsReport` with `metric: AmortizedCost` and
   `timePeriod.start = end = day`. Process the newest day first.
2. **Poll.** Follow the `Location` URL and wait for the `Retry-After` interval. When
   the status is `Completed`, read the manifest (`blobCount`, `byteCount`, `blobs`).
3. **Download.** Stream each blob part immediately. If the SAS link expires,
   request the report again. Spill to the private Blob container only when a part
   exceeds the memory budget; lifecycle rules delete the spool.
4. **Normalize.** Header-driven mapping of EA and MCA variants to the
   FOCUS-equivalent model (section 3). Assign resource, meter and tag-set keys. Keep
   credits, zero-cost and unattributed rows. Identical rows can be legitimate, so
   nothing is de-duplicated.
5. **Stage.** `COPY` into an unlogged staging table in bounded batches.
6. **Reconcile.** The day's `EffectiveCost` total must match the Query API daily
   amortized total within a small tolerance; read both in the same 4-hour refresh
   window. One monthly query at daily granularity costs 1 QPU. On a mismatch,
   retry the day, then flag it.
7. **Swap.** In one transaction, replace that day's partition with the staged
   rows, update the coverage row and bump the dataset version.
8. **Rollups.** Refresh only the affected day in the resource-day, service-day,
   tag-day and meter-month rollups.
9. **Billed cost.** For each month, query the Query API (`ActualCost`) filtered
   to reservation and savings plan purchases and refunds. That costs 1 QPU per
   month and refreshes with the month's cost pulls. This supplies the `BilledCost`
   side without downloading a second full dataset. Purchases are only visible when
   the target is the purchasing subscription. Monthly `BilledCost` is checked
   against the Query API actual-cost total.

**Progressive availability.** Right after the probe, one Query API call (daily
totals by service for 6 months, about 6 QPU) can fill the Executive Summary
trend. Detailed pages fill in as days land.

### 7.2 Telemetry pipeline (daily)

| Collector | Source | Stored as |
| --- | --- | --- |
| Inventory | Resource Graph (existing KQL, 1,000 rows per page) | History table (valid-from and valid-to dates), so inventory history accumulates |
| Advisor, policy, retirements | Resource Graph `advisorresources`, `policyresources`, existing Advisor calls | Dated snapshots |
| Metrics | `metrics:getBatch` on `<region>.metrics.monitor.azure.com`, up to 50 IDs per call, `P1D`; 93 days on the first run, then yesterday | `metric_day` (avg, max, min, total). VM uptime from the daily `VmAvailabilityMetric` average. No 100-resource SQL cap. |
| Recommendations | Reservation and savings plan recommendation APIs | Dated snapshots |
| ARM details | Storage `blobServices`, AI deployments | Paced within the Storage provider's 800 reads per 5 minutes |
| List prices | Retail Prices API by meter ID | Weekly cache; fills empty `PayGPrice` |

Use the Azure SDK `MetricsClient` for `getBatch`; it handles the regional
endpoint and token audience.

### 7.3 Refresh cadence

| Run | When (configurable) | Work | Approximate calls |
| --- | --- | --- | --- |
| Connect and probe | Admin save or credential change | Token, subscription read, Query (1 QPU), one-day Cost Details, Resource Graph count, one `getBatch` | Fewer than 20 |
| Initial backfill | After a successful probe | 183 one-day reports, telemetry, 93 days of metrics | About 183 reports, about 40 Resource Graph pages, hundreds of `getBatch` calls |
| Daily | 03:00 UTC | Trailing 3 days of cost; inventory, Advisor, metrics for yesterday, recommendations | 3 reports, about 40 Resource Graph pages, hundreds of `getBatch` calls |
| Weekly | Sunday | Every day of the open month | Up to 31 reports |
| Month close | Day 7 after month end | Final pull of the closed month, then freeze it | Up to 31 reports |
| Frozen-month check | Daily | Query API monthly totals for stored months; re-open a month that drifts | 1-2 queries |

### 7.4 Throttling and resilience

- Separate token buckets for ARM, Resource Graph, Cost Details, Query and metrics.
  Honor `Retry-After`, `x-ms-ratelimit-*`, `x-ms-user-quota-*` and
  `x-ms-ratelimit-microsoft.costmanagement-qpu-*`. Back off with jitter on 429,
  503 and 529.
- Each day chunk is a leased job in the existing PostgreSQL `jobs` table (lease
  token, heartbeat, attempts, retry time). Work is idempotent and resumes after a
  crash. Limits apply per chunk instead of per upload.
- A capability matrix and circuit breaker sit around each API. A sign-in failure
  (for example `AADSTS53003`) stops the sync and shows that exact error. A 401 or
  403 from one API marks only that data domain unavailable, with the real Azure
  error (for example `RBACAccessDenied` or cost visibility disabled). The rest of
  the sync continues; no zeros are invented.

### 7.5 Data quality

- A coverage row per day records state (complete, pending, failed, frozen), row
  count, totals, Query API totals and report bytes.
- Missing days are never shown as zero spend; the existing UI rule is kept.
- Mixed currencies remain an explicit error, as today.

## 8. PostgreSQL model

| Table | Purpose |
| --- | --- |
| `sync_target` | Subscription, target tenant, SP client ID, Key Vault secret reference, history months, close window, schedule |
| `sync_capability` | Status per API, last check, Azure error code |
| `sync_chunk` | Domain, day or month, state, attempts, bytes, rows, totals, lease |
| `dim_resource`, `dim_meter`, `dim_tagset` | Surrogate keys; tags stored once per distinct set (hash plus `jsonb`) |
| `cost_fact_day` | Partitioned by charge date: day, resource, meter, tag set, pricing and charge category, commitment, quantity, effective, billed, list and contracted cost |
| `cost_resource_day`, `cost_service_day`, `cost_tag_day`, `cost_meter_month` | Rollups that the report pages read |
| `inventory_history`, `advisor_snapshot`, `policy_snapshot`, `recommendation_snapshot` | Telemetry, dated |
| `metric_day` | Partitioned monthly; one row per resource, metric and day |
| `dataset_version` | Pointer that invalidates API caches after each swap |

Partitioning keeps refreshes cheap. Use daily partitions for open and settling
months, then compact each closed month into one monthly partition, so 13 months
stay well under 100 partitions. Use BRIN indexes on dates for large facts and
`(resource_key, day)` B-tree indexes on rollups. The existing `jobs`, snapshot,
record-paging and chat-evidence tables stay. The current GP `Standard_D4ds_v5`
with 256 GiB is a reasonable start. Tune bulk-load settings (WAL size, maintenance
memory) and consider 8 vCores for 13 months or heavy concurrent use.

## 9. Architecture

The diagram at the top of this document is drawn with the official
[Azure architecture icons](https://learn.microsoft.com/azure/architecture/icons/).
The [SVG](images/api-architecture.svg) is the editable source.

| Component | Responsibility |
| --- | --- |
| Web (Container Apps, public HTTPS) | Dashboards and Admin; nginx reverse proxy to the internal API |
| API (Container Apps, internal ingress) | Admin configuration, capability status, SQL-backed report pages, chat |
| Sync scheduler (Container Apps job, cron) | Enqueues the daily, weekly and month-close plans |
| Ingestion workers (Container Apps, 1-N replicas) | Lease chunks; Cost Details, Query, Resource Graph, metrics and recommendation collectors; normalize, stage, swap, roll up |
| PostgreSQL (private endpoint) | Facts, rollups, telemetry, jobs, coverage, capabilities |
| Blob (private endpoint) | Transient CSV spool and report artifacts |
| Key Vault (private endpoint) | SP secret or certificate. Workers read it with managed identity. |
| Foundry (private endpoint) | Optional grounded chat |
| NAT Gateway | Static egress IP for all target calls |
| Azure Firewall (optional) | UDR and FQDN allowlist |
| Target tenant | Entra ID token, Cost Management, Resource Graph, Advisor, Azure Monitor; read-only |
| Microsoft public endpoints | Cost Details download blob (SAS) and Retail Prices API; no target credential |

API catalogue (the target SP signs every call unless noted):

| Purpose | Request | Notes |
| --- | --- | --- |
| Token | `POST https://login.microsoftonline.com/{targetTenant}/oauth2/v2.0/token` | Client credentials; scope `https://management.azure.com/.default` for ARM calls (the metrics client requests its own audience) |
| Cost Details | `POST /subscriptions/{id}/providers/Microsoft.CostManagement/generateCostDetailsReport?api-version=2025-03-01` | `AmortizedCost`, one day |
| Report status | `GET` the `Location` URL (`.../costDetailsOperationStatus/{operationId}`) | Wait for `Retry-After` |
| Report download | `GET {blobLink}` | Microsoft-managed blob, SAS; no bearer token |
| Aggregates | `POST /subscriptions/{id}/providers/Microsoft.CostManagement/query?api-version=2025-03-01` | Reconciliation, purchases, first summary |
| Resource Graph | `POST /providers/Microsoft.ResourceGraph/resources` | Existing KQL; `$top=1000` and `$skipToken` |
| Metrics | `POST https://{region}.metrics.monitor.azure.com/subscriptions/{id}/metrics:getBatch?api-version=2023-10-01` | Up to 50 IDs per call |
| Recommendations | `Microsoft.Consumption/reservationRecommendations`, `Microsoft.CostManagement/benefitRecommendations` | Existing calls |
| List prices | `GET https://prices.azure.com/api/retail/prices` | Anonymous |

## 10. Network and private endpoints

**Kept from the baseline:**

- PostgreSQL, Blob, Key Vault, ACR and Foundry have public network access disabled.
  They're reached only through private endpoints and `privatelink.*` DNS zones
  linked to the VNet.
- The API has internal ingress only. Images build on the private builder and are
  pulled from the private Premium ACR with managed identities.
- The web front end stays on public HTTPS. If the dashboard itself must be
  private, use an internal Container Apps environment published through
  Application Gateway WAF or Front Door Premium with Private Link. That requires a
  new environment (decision D3).

**Added for API-only:**

- **NAT Gateway (Standard SKU) on the Container Apps subnet.** All target calls leave
  from one static IP. Container Apps supports this only in workload-profile
  environments, which the baseline already uses; the StandardV2 NAT SKU isn't
  supported. The customer can allow this IP in a location-based Conditional
  Access policy for workload identities, which requires Workload Identities
  Premium in their tenant.
- **Optional Azure Firewall with a user-defined route** for an FQDN allowlist:
  - `login.microsoftonline.com`
  - `management.azure.com`
  - `<region>.metrics.monitor.azure.com` for each target region
  - the Cost Details download host (Microsoft-managed `*.blob.core.windows.net`;
    record the exact host in Phase 0)
  - `prices.azure.com`
  - the Container Apps platform dependencies.

  Drop the ECB exchange-rate call or allow its host.
- **DNS fallback.** Set `resolutionPolicy: NxDomainRedirect` on the
  `privatelink.blob.core.windows.net` VNet link. Then a Microsoft-managed report
  blob that itself uses a private-link CNAME still resolves publicly instead of
  failing with NXDOMAIN.

**Why there is no private endpoint to the target APIs.** Cost Management, ARM,
Resource Graph and the metrics endpoints are control-plane services reached
through public endpoints. Their only private option, ARM Resource Management
Private Link, needs Owner on a subscription *and* Owner or Contributor at the
target tenant's root management group, and applies tenant-wide. A Reader can't
set that up. The traffic is TLS-encrypted and token-authorized, and the SP is
read-only. Microsoft states that traffic between its datacenters stays on its
global network and never crosses the public internet.

## 11. Security

- **Read-only by construction.** Extend the current ARM guard into an allowlist:
  `GET` plus the read-only `POST` operations (Cost Details, Query, Forecast,
  Resource Graph, `metrics:getBatch`). Reject everything else, even if a customer
  supplies an over-privileged SP.
- **Credentials.** Keep them in the private Key Vault (current design) and prefer
  a certificate over a client secret. Secrets never reach PostgreSQL, the browser
  or logs.
- **Data handling.** Raw CSV is deleted after the spool TTL. Facts follow a rolling
  13-month retention. PostgreSQL stays private and encrypted at rest.
- **Admin access.** Decision D1 below.

## 12. Risks and mitigations

| Risk | Impact | Mitigation |
| --- | --- | --- |
| Cost Details is slow or throttled at this volume | Longer backfill | One-day chunks, adaptive concurrency, newest-first, Phase 0 measurement. For one oversized day, use resource-group-scope reports plus a reconciliation pass. |
| Cost visibility disabled (EA AO view charges, MCA policy, CSP policy) | No cost data | The probe detects it, Admin shows the exact setting to enable, and telemetry still loads |
| Pay-as-you-go or Visual Studio subscription | No Cost Details API | Legacy Consumption Usage Details API (paged, prone to timeouts at volume), or declare it unsupported |
| Conditional Access blocks the SP (`AADSTS53003`) | No token | NAT static IP plus a customer CA exclusion, shown as a distinct error |
| Late changes after a month is frozen | Small drift | Daily Query API month-total check re-opens the month |
| Query QPU quota is shared tenant-wide | 429 on Query | About 20 QPU a day; back off on the QPU headers |
| 93-day metric retention | No 6-month utilization | Label the windows; daily metrics accumulate from first sync |
| EA versus MCA schema differences, API version changes | Parse failures | Header-driven mapping and contract tests with sample files of each agreement type |
| Anonymous workspaces each run their own sync | Multiplied storage and tenant API load | Decision D1: one target per deployment |
| Customer later grants Cost Management Contributor and storage | n/a | FOCUS Exports become possible; the normalizer and partition swap can accept export files without a redesign |

## 13. Code-base impact

| Keep | Replace | Remove | Add |
| --- | --- | --- | --- |
| Report builder and 18 pages; SQL projections and paging; PostgreSQL job leasing; Key Vault credential handling; target SP credential provider; Resource Graph KQL; Advisor and recommendation calls; private infrastructure and deployment scripts | FOCUS upload and parser with the Cost Details collector and normalizer; per-resource metrics with `getBatch`; `cost_rows` and `cost_daily` with partitioned facts and rollups; the Admin upload UI with connection, capability and sync status; the manual-mode ARM guard with a read-only allowlist | Upload endpoints, chunk storage and upload tables (after migration); FOCUS-specific upload limits | Sync scheduler job, NAT Gateway, optional firewall and UDR, DNS link resolution policy (Bicep); sync, coverage and capability tables |

## 14. Phased plan

| Phase | Scope | Exit criteria |
| --- | --- | --- |
| **0. Go/no-go spike (1-2 days, read-only)** | From the hosting VNet with the customer's Reader SP: get a token from the NAT IP; run Query API monthly totals; generate one-day and seven-day Cost Details reports and measure time, bytes, rows and blob host; count Resource Graph resources; run one `getBatch`; call the recommendation APIs | Cost visible; Cost Details works; a day is about 1 GB or less; a one-day report takes 10 minutes or less. Record rows per resource per day. |
| 1. Cost pipeline | Schema and partitions, Cost Details collector, normalizer, reconciliation, swap, rollups, backfill and daily refresh | 6-month backfill complete and reconciled to the Query API |
| 2. Telemetry | `getBatch` collectors, inventory history, snapshots; remove per-day metric loops and the SQL cap | 40,000-resource telemetry run in under 1 hour |
| 3. Product | Wire pages to the new facts, Admin sync UI, retire the upload path | All 18 pages populated from API data |
| 4. Infrastructure | NAT Gateway, scheduler job, DNS policy, optional firewall, deployment scripts and docs | Private deployment passes the existing staged runner |
| 5. Scale validation | Synthetic 40,000 resources x 183 days through the existing scale harness, then a customer dry run | Measured timings and limits documented |

## 15. Decisions needed

| ID | Decision | Recommendation |
| --- | --- | --- |
| D1 | Workspace model: anonymous per-browser workspaces (today) or one target per deployment | One target per deployment, with Admin protected by Entra sign-in or limited to a private network. Viewers can stay anonymous if that is acceptable. |
| D2 | History depth | 6 months by default, configurable up to 13 |
| D3 | Dashboard exposure | Keep public HTTPS, or move to an internal environment behind WAF (new environment) |
| D4 | Egress control | NAT only, or NAT plus a firewall FQDN allowlist |
| D5 | Credential type | Certificate preferred over client secret |

## References

- [Get small cost datasets on demand (Cost Details API)](https://learn.microsoft.com/azure/cost-management-billing/automate/get-small-usage-datasets-on-demand)
- [Choose a cost details solution](https://learn.microsoft.com/azure/cost-management-billing/automate/usage-details-best-practices)
- [Manage costs with automation: data latency and rate limits](https://learn.microsoft.com/azure/cost-management-billing/costs/manage-automation)
- [Understand and work with scopes (feature behavior per role)](https://learn.microsoft.com/azure/cost-management-billing/costs/understand-work-scopes)
- [Assign access to Cost Management data](https://learn.microsoft.com/azure/cost-management-billing/costs/assign-access-acm-data)
- [Understand Cost Management data](https://learn.microsoft.com/azure/cost-management-billing/costs/understand-cost-mgt-data)
- [Get cost details for a pay-as-you-go subscription](https://learn.microsoft.com/azure/cost-management-billing/automate/get-usage-details-legacy-customer)
- [Convert Cost Management data to FOCUS](https://learn.microsoft.com/cloud-computing/finops/focus/convert)
- [Query - Usage REST API](https://learn.microsoft.com/rest/api/cost-management/query/usage)
- [Savings plan benefit recommendations](https://learn.microsoft.com/rest/api/cost-management/benefit-recommendations/list)
- [Azure Resource Manager throttling](https://learn.microsoft.com/azure/azure-resource-manager/management/request-limits-and-throttling)
- [Guidance for throttled requests in Azure Resource Graph](https://learn.microsoft.com/azure/governance/resource-graph/concepts/guidance-for-throttled-requests)
- [Migrate from the metrics API to the getBatch API](https://learn.microsoft.com/azure/azure-monitor/metrics/migrate-to-batch-api)
- [Azure Monitor Metrics retention](https://learn.microsoft.com/azure/azure-monitor/metrics/data-platform-metrics#retention-of-metrics)
- [Azure Container Apps networking and NAT Gateway](https://learn.microsoft.com/azure/container-apps/custom-virtual-networks)
- [Fallback to internet for Azure Private DNS zones](https://learn.microsoft.com/azure/dns/private-dns-fallback)
- [Conditional Access for workload identities](https://learn.microsoft.com/entra/identity/conditional-access/workload-identity)
- [Create a private link for managing Azure resources](https://learn.microsoft.com/azure/azure-resource-manager/management/create-private-link-access-commands)
- [Microsoft global network](https://learn.microsoft.com/azure/networking/microsoft-global-network)
