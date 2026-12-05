# MeghKoshaAI - manual FOCUS workspaces

> **Branch `feature/api-only-reader-ingestion`.** Cost data comes from the Azure Cost
> Management API through a Reader service principal you create yourself; no FOCUS
> export or upload is needed (upload remains as a fallback). Admin shows the status
> of the first load step by step, then the dashboard fills with the loaded data.
> Start with [deploy and operate](docs/api-only-deployment.md); the reasoning, limits
> and sizing are in [API-only feasibility and architecture](docs/api-only-feasibility.md). Current status and open blockers: [docs/api-only-status-and-blockers.md](docs/api-only-status-and-blockers.md).
> The sections below still describe the manual FOCUS baseline this branch extends.

Branch: `feature/manual-focus-service-principal`, based on the private PostgreSQL
feature branch. The [implementation plan and status](.azure/deployment-plan.md)
record the requirements, architecture, tasks and verification results.

## What changed

- **No application login:** opening the site creates an isolated anonymous browser
  workspace. Other visitors cannot see its reports, credentials or uploads.
- **One subscription at a time:** enter the target subscription ID in **Admin**.
- **Manual FOCUS input:** upload FOCUS 1.2 (dataset version `1.2-preview`) CSV or
  gzip CSV files, including all report
  partitions. A successful replacement replaces the active dashboard; reports
  are not silently appended.
- **Any uploaded duration:** short/partial periods and histories beyond six months
  are supported. There is no 12-month selection or 366-day query restriction.
- **Optional service principal:** FOCUS alone creates financial dashboards. Add
  client ID and client secret (tenant ID is optional and detected from the
  subscription) to enable live Azure evidence using a
  manually provisioned **Reader** service principal.
- **No budgets or automated exports:** no budget controls, native export setup,
  scheduled cost pulls, target IAM grants, or user-sign-in registration stages.
- **Private PostgreSQL and larger ACA resources:** background workers ingest
  evidence; the original report uses bounded SQL projections and pagination.
- **Private ACR is preserved:** Premium, public access disabled, admin disabled,
  existing private endpoints, managed-identity pulls and private build VM path.

## Using the application

1. Open **Admin** and save the target subscription UUID.
2. Leave service-principal credentials off for a FOCUS-only financial dashboard,
   or supply all three credential fields for Azure enrichment.
3. Select the CSV/gzip report files and choose **Upload and generate dashboard**.
4. Follow upload and background-job status. Interrupted uploads can be resumed
   after reselecting the same files; existing chunk hashes are checked.
5. On success, the Report view opens with the new dataset and its complete
   uploaded date range. The previous complete report stays available while a
   replacement is processing or if it fails.

Without a service principal, inventory, Advisor, uptime, governance and
optimization sections requiring Azure APIs explicitly show unavailable evidence.
They do not fall back to the visitor's account or the hosting managed identity.
Adding/removing credentials can rebuild the already uploaded report.

The customer creates the service principal and Reader grant themselves. Connection
validation checks authentication and subscription readability, not a proof that
there are no additional/inherited role assignments. The application issues
read-only target operations even if an overly privileged principal is supplied.
Some recommendation/metric APIs may require permissions beyond Reader; those
optional results remain unavailable rather than blocking uploaded financial data.

## Architecture

![MeghKoshaAI architecture](docs/images/architecture.png)

Diagram source: [architecture.svg](docs/images/architecture.svg), drawn with the official
[Azure architecture icons](https://learn.microsoft.com/azure/architecture/icons/).
The browser reaches the web front end over HTTPS. The API and the isolated
assessment worker use private Blob, PostgreSQL and Key Vault. Foundry chat and the
target-subscription Reader calls are optional. A private build VM publishes images
to the private ACR.

Files transfer in 8 MiB chunks through the API, so the browser does not need
network access to private storage. PostgreSQL persists resumable checkpoints.
The worker replays CSV input without retaining all raw resource/day records in
Python memory. Daily evidence is normalized using SQL staging and bounded COPY
batches; financial totals cover all selected evidence, not just the visible page.
Only lease-fenced, complete publications replace the workspace's active dataset.

Target Azure calls use `ClientSecretCredential`. Hosting managed identities still
authenticate to PostgreSQL, Blob, Key Vault, ACR and optional Foundry. Target
tenant and hosting tenant are separate configuration concepts.

## Screenshots

Captured from a deployed instance with a small **synthetic** FOCUS 1.2 sample
(a fictional "Contoso Demo Subscription"); no real tenant, subscription or cost data.
Without the optional Reader service principal, the live Azure sections show
"Unavailable" by design.

| | |
| --- | --- |
| ![Admin: target subscription and FOCUS upload](docs/images/admin.png) | ![Executive Summary](docs/images/executive-summary.png) |
| Admin: target subscription, optional service principal and upload | Executive Summary with period comparison |
| ![Subscription Breakdown](docs/images/subscription-breakdown.png) | ![Cost Anomalies](docs/images/cost-anomalies.png) |
| Subscription Breakdown by resource | Cost Anomalies and period cost spikes |

![Cost by Tags/Application](docs/images/cost-by-tags.png)

## Deploy

Use the [manual FOCUS deployment guide](docs/manual-focus-deployment.md). It
includes the plan-only command, prerequisites, approved rollout, stages, sizing,
recovery and migration restrictions.

### Quick start: first deployment from a clean Windows checkout

Replace the placeholders; no secret is needed. Sign in with
`az login --tenant $TenantId` and `azd auth login --tenant-id $TenantId` first if
the sessions have expired.

```powershell
$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $true

New-Item -ItemType Directory C:\src -Force | Out-Null
Set-Location C:\src
git clone --branch feature/manual-focus-service-principal --single-branch `
    https://github.com/Saby007/MeghKoshaAI.git MeghKoshaAI-manual
Set-Location .\MeghKoshaAI-manual
git rev-parse HEAD     # confirm it is the reviewed commit or later
git status --short     # must print nothing

$TenantId = '<hosting-tenant-uuid>'
$HostingSubscriptionId = '<hosting-subscription-uuid>'
$EnvName = 'meghkoshaai-manual-1'

az account set --subscription $HostingSubscriptionId

.\scripts\deploy-end-to-end.ps1 -EnvironmentName $EnvName -SubscriptionId $HostingSubscriptionId `
    -Location centralindia -FoundryLocation eastus2
```

Without `-ApproveAll` the runner asks for approval before provisioning. To roll a
newer commit onto the same environment, `git pull` and rerun the script with
`-ApproveApplicationUpdate` (see the deployment guide).

To inspect the plan without any Azure calls:

```powershell
.\scripts\deploy-end-to-end.ps1 `
    -EnvironmentName 'meghkoshaai-manual' `
    -SubscriptionId '<hosting-subscription-uuid>' `
    -PlanOnly
```

The staged workflow is **Initialize -> Foundation -> Build -> Bootstrap ->
Release -> Verify -> StopBuilder**. There are no Identity or Permissions stages.
The existing private builder builds the exact reviewed, published source commit;
it never receives a GitHub token or temporarily opens ACR.

Default starting configuration:

| Component | Configuration |
| --- | --- |
| API | 2 vCPU / 4 GiB; minimum one replica |
| Assessment worker | 4 vCPU / 8 GiB; one replica |
| PostgreSQL | General Purpose `Standard_D4ds_v5`, 256 GiB |
| ACR | Private Premium, unchanged |
| Credentials | Dedicated private Key Vault, exact secret versions |

These are configurable starting sizes, not a production capacity guarantee.
The standard staged rollout retains private Foundry/Model Router chat and its
regional quota/cost prerequisites. The separate hosted-agent narrator stays off.

## Data semantics and operating boundaries

- **Replacement is workspace-specific.** Other browsers/visitors have separate
  workspaces, even if they enter the same subscription ID.
- A new report must include all history/partitions to retain. Exact duplicate
  files within a batch are rejected; legitimate repeated-looking billing rows
  are not guessed to be duplicates.
- FOCUS `EffectiveCost` is the financial basis. Credits, zero costs and
  unattributed charges are retained. Mixed currencies, invalid rows and
  out-of-scope subscriptions fail explicitly.
- Coverage comes from uploaded charge dates, not file names or export-run APIs.
  Missing dates are not treated as verified zero spend. Import validation does
  not attest invoice completeness.
- Monthly optimization figures use the latest uploaded charge month, labelled
  when partial. Historical views cover all uploaded months. Live inventory and
  metrics do not reconstruct historical configurations beyond Azure retention.
- CSV/gzip are supported; unzip exported bundles before selecting partitions.
  ZIP, Parquet, XLSX and non-FOCUS Cost Details formats are not supported.
- Default admission limits include 4 GiB raw/compressed input, 8 GiB expanded CSV,
  20 million input/history rows and bounded response/detail dimensions. Use gzip
  and review `APP_ASSESSMENT_LIMITS` for larger reports. Capacity failures are
  explicit; there is no silent truncation of financial totals.
- Anonymous browser capability cookies are HttpOnly/Secure/SameSite, and mutations
  require a workspace CSRF token. No SP secret or capability is put in localStorage.
- A workspace expires after seven days by default (`APP_WORKSPACE_TTL_DAYS`,
  configurable 1-90). Clearing/losing its cookie requires a new upload; there is
  no account-based recovery. Expiry is an access boundary, not automatic deletion
  of Blob archives, database snapshots or Key Vault versions.
- Public uploads can incur storage/compute costs. Configure quotas, monitoring,
  retention/cleanup and an approved network/WAF boundary for the intended audience.
  Anonymous workspaces do not provide per-person audit identities.
- Use a **new deployment environment** for this branch. Existing Entra/export
  deployments require a reviewed migration; incremental Bicep does not stop or
  remove old scheduled jobs or revoke old role assignments.

### Scale and known limitations

Large estates (for example more than 10,000 resources) are designed for but
**have not been load-tested**. Plan for validation before relying on them.

- **Designed for volume.** Uploads are chunked and resumable; the worker streams
  CSV into PostgreSQL in bounded batches; Resource Graph inventory is paged
  (1,000 rows per request, with throttling retries). Budgets (4 GiB input, 8 GiB
  expanded, 20 million CSV/history rows, 500,000 inventory rows by default; the
  `ASSESSMENT_*` worker settings) stop a run with an explicit error instead of
  truncating totals. The worker also stops near 85% of its memory limit.
- **Azure SQL metrics are capped at 100 resources** per run, so larger SQL
  estates get partial metric evidence.
- **Per-resource metric collection is untested at 10,000+ resources.** Runs are
  bounded by the worker timeout (one hour by default).
- **Report UI responsiveness with thousands of table rows is unverified.**
- **Capacity.** The default worker (4 vCPU / 8 GiB) and PostgreSQL sizes are
  starting points. Roughly 10,000 resources over 90 days is about 1-2 million FOCUS
  rows, within the default row budget; validate time and memory for your data.
- Without the optional Reader service principal, live-Azure sections (inventory,
  Advisor, wastage, savings, idle resources) show "Unavailable" by design. Previous
  period and cost-spike tiles need uploaded data covering the preceding period.

## Validation

Focused checks cover anonymous workspace/CSRF isolation, no-SP processing, SP
credential lifetime, optional enrichment errors, arbitrary/20-month inputs,
chunk retries, replacement/failure atomicity, SQL publication and report UI.
The private deployment runner is exercised with offline Azure/AZD stubs, and
Bicep is compiled locally.

See the [plan/status document](.azure/deployment-plan.md) for actual counts, scale
measurements, remaining deployment-time checks and limitations. No Azure resource
deployment is implied by these local checks.

```powershell
Set-Location .\api
python -m pip install -r requirements-dev.txt
python -m pytest -q tests\test_manual_focus.py

# Dedicated loopback test database only:
$env:ASSESSMENT_TEST_DSN = 'postgresql://<local-test-user>@127.0.0.1:<port>/meghkosha_test'
python -m pytest -q tests\test_manual_postgres.py
$env:RUN_MANUAL_SCALE_TEST = '1'
python -m pytest -q -s tests\test_manual_scale_postgres.py
```

```powershell
Set-Location .\web
npm ci
npm run build
# Node versions with experimental Web Storage may need this for jsdom tests:
$env:NODE_OPTIONS = '--no-experimental-webstorage'
npm test
```
