CREATE SCHEMA IF NOT EXISTS assessments;
REVOKE ALL ON SCHEMA assessments FROM PUBLIC;
CREATE EXTENSION IF NOT EXISTS pg_trgm;

CREATE TABLE IF NOT EXISTS assessments.snapshots (
    tenant_id text NOT NULL,
    snapshot_id text NOT NULL,
    scope_hash text NOT NULL,
    subscription_ids jsonb NOT NULL,
    stale_days integer NOT NULL,
    created_at timestamptz NOT NULL,
    summary jsonb NOT NULL,
    blob_name text NOT NULL,
    published boolean NOT NULL DEFAULT false,
    PRIMARY KEY (tenant_id, snapshot_id)
);
CREATE INDEX IF NOT EXISTS snapshots_latest
    ON assessments.snapshots (tenant_id, scope_hash, created_at DESC)
    WHERE published;
ALTER TABLE assessments.snapshots ADD COLUMN IF NOT EXISTS period_start text NOT NULL DEFAULT '';
ALTER TABLE assessments.snapshots ADD COLUMN IF NOT EXISTS chat_evidence jsonb;
ALTER TABLE assessments.snapshots ADD COLUMN IF NOT EXISTS serving_version integer NOT NULL DEFAULT 0;
ALTER TABLE assessments.snapshots ADD COLUMN IF NOT EXISTS collection_context jsonb NOT NULL DEFAULT '{}';
ALTER TABLE assessments.snapshots ADD COLUMN IF NOT EXISTS anomaly_metadata jsonb;
CREATE TABLE IF NOT EXISTS assessments.anomaly_parts (
    tenant_id text NOT NULL,
    snapshot_id text NOT NULL,
    ordinal integer NOT NULL,
    content bytea NOT NULL,
    PRIMARY KEY (tenant_id, snapshot_id, ordinal),
    FOREIGN KEY (tenant_id, snapshot_id) REFERENCES assessments.snapshots ON DELETE CASCADE
);
UPDATE assessments.snapshots SET period_start=summary#>>'{reportMetadata,periodStart}'
    WHERE period_start='' AND summary#>>'{reportMetadata,periodStart}' IS NOT NULL;
CREATE INDEX IF NOT EXISTS snapshots_period
    ON assessments.snapshots (tenant_id,scope_hash,period_start,created_at DESC) WHERE published;

CREATE TABLE IF NOT EXISTS assessments.collections (
    tenant_id text NOT NULL,
    snapshot_id text NOT NULL,
    path text NOT NULL,
    record_count bigint NOT NULL CHECK (record_count >= 0),
    PRIMARY KEY (tenant_id, snapshot_id, path),
    FOREIGN KEY (tenant_id, snapshot_id)
        REFERENCES assessments.snapshots ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS assessments.records (
    tenant_id text NOT NULL,
    snapshot_id text NOT NULL,
    path text NOT NULL,
    ordinal bigint NOT NULL,
    subscription_id text NOT NULL,
    resource_id text NOT NULL,
    search_text text NOT NULL,
    payload jsonb NOT NULL,
    payload_bytes integer NOT NULL CHECK (payload_bytes > 0),
    PRIMARY KEY (tenant_id, snapshot_id, path, ordinal),
    FOREIGN KEY (tenant_id, snapshot_id, path)
        REFERENCES assessments.collections ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS records_subscription
    ON assessments.records (tenant_id, snapshot_id, path, subscription_id, ordinal);
CREATE INDEX IF NOT EXISTS records_resource
    ON assessments.records (tenant_id, snapshot_id, resource_id);
CREATE INDEX IF NOT EXISTS records_search
    ON assessments.records USING gin (search_text gin_trgm_ops);

CREATE TABLE IF NOT EXISTS assessments.cost_rows (
    tenant_id text NOT NULL,
    snapshot_id text NOT NULL,
    detail_id text NOT NULL,
    ordinal integer NOT NULL,
    subscription_id text NOT NULL,
    resource_id text NOT NULL,
    resource_key text NOT NULL,
    resource_group text NOT NULL,
    service_name text NOT NULL,
    region text NOT NULL,
    resource_type text NOT NULL,
    normalized_tags jsonb NOT NULL,
    metadata jsonb NOT NULL,
    PRIMARY KEY (tenant_id, snapshot_id, detail_id),
    UNIQUE (tenant_id, snapshot_id, ordinal),
    FOREIGN KEY (tenant_id, snapshot_id) REFERENCES assessments.snapshots ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS cost_rows_resource
    ON assessments.cost_rows (tenant_id, snapshot_id, resource_id);
CREATE INDEX IF NOT EXISTS cost_rows_subscription
    ON assessments.cost_rows (tenant_id, snapshot_id, subscription_id);
CREATE INDEX IF NOT EXISTS cost_rows_tags
    ON assessments.cost_rows USING gin (normalized_tags);
CREATE TABLE IF NOT EXISTS assessments.cost_daily (
    tenant_id text NOT NULL,
    snapshot_id text NOT NULL,
    detail_id text NOT NULL,
    charge_date date NOT NULL,
    amount double precision NOT NULL,
    PRIMARY KEY (tenant_id, snapshot_id, charge_date, detail_id),
    FOREIGN KEY (tenant_id, snapshot_id, detail_id) REFERENCES assessments.cost_rows ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS cost_daily_resource_dates
    ON assessments.cost_daily (tenant_id, snapshot_id, detail_id, charge_date);

CREATE OR REPLACE FUNCTION assessments.refresh_serving_statistics(include_details boolean)
RETURNS void
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog
AS $$
BEGIN
    ANALYZE assessments.cost_rows;
    IF include_details THEN
        ANALYZE assessments.cost_daily;
        ANALYZE assessments.records;
    END IF;
END
$$;
REVOKE ALL ON FUNCTION assessments.refresh_serving_statistics(boolean) FROM PUBLIC;

CREATE TABLE IF NOT EXISTS assessments.jobs (
    job_id uuid PRIMARY KEY,
    tenant_id text NOT NULL,
    requested_by text NOT NULL,
    scope_hash text NOT NULL,
    subscription_ids jsonb NOT NULL,
    stale_days integer NOT NULL,
    status text NOT NULL CHECK (status IN ('queued', 'running', 'succeeded', 'failed', 'cancelled')),
    phase text NOT NULL DEFAULT 'queued',
    created_at timestamptz NOT NULL DEFAULT now(),
    started_at timestamptz,
    completed_at timestamptz,
    next_attempt_at timestamptz NOT NULL DEFAULT now(),
    lease_until timestamptz,
    lease_token uuid,
    attempts integer NOT NULL DEFAULT 0,
    snapshot_id text,
    error_code text,
    error_message text
);
CREATE UNIQUE INDEX IF NOT EXISTS jobs_active_scope
    ON assessments.jobs (tenant_id, scope_hash)
    WHERE status IN ('queued', 'running');
CREATE INDEX IF NOT EXISTS jobs_claim
    ON assessments.jobs (next_attempt_at, created_at)
    WHERE status IN ('queued', 'running');
CREATE INDEX IF NOT EXISTS jobs_scope_history
    ON assessments.jobs (tenant_id, scope_hash, created_at DESC);
ALTER TABLE assessments.jobs ADD COLUMN IF NOT EXISTS task_kind text NOT NULL DEFAULT 'assessment';
ALTER TABLE assessments.jobs ADD COLUMN IF NOT EXISTS task_payload jsonb NOT NULL DEFAULT '{}';
ALTER TABLE assessments.jobs ADD COLUMN IF NOT EXISTS result_metadata jsonb;
CREATE TABLE IF NOT EXISTS assessments.artifact_parts (
    tenant_id text NOT NULL,
    job_id uuid NOT NULL REFERENCES assessments.jobs ON DELETE CASCADE,
    ordinal integer NOT NULL,
    content bytea NOT NULL,
    PRIMARY KEY (tenant_id, job_id, ordinal)
);
CREATE TABLE IF NOT EXISTS assessments.action_events (
    tenant_id text NOT NULL,
    scope_hash text NOT NULL,
    action_id text NOT NULL,
    version integer NOT NULL,
    payload jsonb NOT NULL,
    event_id text NOT NULL,
    previous_event text,
    PRIMARY KEY (tenant_id, scope_hash, action_id, version)
);
CREATE TABLE IF NOT EXISTS assessments.control_state (
    tenant_id text NOT NULL,
    namespace text NOT NULL,
    key text NOT NULL,
    version bigint NOT NULL DEFAULT 1,
    payload jsonb NOT NULL,
    lease_token uuid,
    lease_until timestamptz,
    PRIMARY KEY (tenant_id, namespace, key)
);

CREATE TABLE IF NOT EXISTS assessments.azure_request_budgets (
    scope_key text PRIMARY KEY,
    next_at timestamptz NOT NULL
);

CREATE TABLE IF NOT EXISTS assessments.workspaces (
    workspace_id uuid PRIMARY KEY,
    capability_hash text NOT NULL,
    configuration_revision integer NOT NULL DEFAULT 0,
    active_dataset uuid,
    created_at timestamptz NOT NULL DEFAULT now(),
    expires_at timestamptz NOT NULL
);
CREATE INDEX IF NOT EXISTS workspaces_expiry ON assessments.workspaces(expires_at);

CREATE TABLE IF NOT EXISTS assessments.workspace_connections (
    workspace_id uuid NOT NULL REFERENCES assessments.workspaces ON DELETE CASCADE,
    revision integer NOT NULL,
    subscription_id text NOT NULL,
    subscription_name text NOT NULL,
    target_tenant_id text,
    client_id text,
    secret_version text,
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (workspace_id, revision),
    CHECK ((target_tenant_id IS NULL AND client_id IS NULL AND secret_version IS NULL)
        OR (target_tenant_id IS NOT NULL AND client_id IS NOT NULL AND secret_version IS NOT NULL))
);

CREATE TABLE IF NOT EXISTS assessments.uploads (
    dataset_id uuid PRIMARY KEY,
    workspace_id uuid NOT NULL REFERENCES assessments.workspaces ON DELETE CASCADE,
    subscription_id text NOT NULL,
    status text NOT NULL DEFAULT 'uploading'
        CHECK (status IN ('uploading','queued','processing','ready','failed')),
    created_at timestamptz NOT NULL DEFAULT now(),
    job_id uuid REFERENCES assessments.jobs,
    coverage jsonb,
    error_message text
);
CREATE INDEX IF NOT EXISTS uploads_workspace
    ON assessments.uploads(workspace_id, created_at DESC);
CREATE TABLE IF NOT EXISTS assessments.upload_files (
    file_id uuid PRIMARY KEY,
    dataset_id uuid NOT NULL REFERENCES assessments.uploads ON DELETE CASCADE,
    ordinal integer NOT NULL,
    name text NOT NULL,
    total_bytes bigint NOT NULL CHECK (total_bytes > 0),
    received_bytes bigint NOT NULL DEFAULT 0,
    sha256 text,
    UNIQUE (dataset_id, ordinal),
    CHECK (received_bytes >= 0 AND received_bytes <= total_bytes)
);
CREATE TABLE IF NOT EXISTS assessments.upload_chunks (
    file_id uuid NOT NULL REFERENCES assessments.upload_files ON DELETE CASCADE,
    byte_offset bigint NOT NULL CHECK (byte_offset >= 0),
    byte_length integer NOT NULL CHECK (byte_length > 0),
    sha256 text NOT NULL,
    PRIMARY KEY (file_id, byte_offset)
);

-- API-sourced cost data: day files cached in Blob, assembled into a dataset for the existing report build.
ALTER TABLE assessments.uploads ADD COLUMN IF NOT EXISTS source text NOT NULL DEFAULT 'upload';
ALTER TABLE assessments.upload_files ADD COLUMN IF NOT EXISTS blob_path text;

CREATE TABLE IF NOT EXISTS assessments.sync_runs (
    run_id uuid PRIMARY KEY,
    workspace_id uuid NOT NULL REFERENCES assessments.workspaces ON DELETE CASCADE,
    subscription_id text NOT NULL,
    configuration_revision integer NOT NULL,
    history_days integer NOT NULL,
    window_start date NOT NULL,
    window_end date NOT NULL,
    automatic boolean NOT NULL DEFAULT false,
    status text NOT NULL DEFAULT 'queued'
        CHECK (status IN ('queued','running','building','succeeded','failed','cancelled')),
    phase text NOT NULL DEFAULT 'queued',
    days_total integer NOT NULL DEFAULT 0,
    days_done integer NOT NULL DEFAULT 0,
    days_failed integer NOT NULL DEFAULT 0,
    rows_loaded bigint NOT NULL DEFAULT 0,
    bytes_downloaded bigint NOT NULL DEFAULT 0,
    api_calls integer NOT NULL DEFAULT 0,
    throttled integer NOT NULL DEFAULT 0,
    reconciled_days integer,
    mismatched_days integer,
    capabilities jsonb,
    message text,
    error_code text,
    error_message text,
    job_id uuid,
    build_job_id uuid,
    dataset_id uuid,
    created_at timestamptz NOT NULL DEFAULT now(),
    started_at timestamptz,
    completed_at timestamptz,
    updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS sync_runs_workspace ON assessments.sync_runs(workspace_id, created_at DESC);

CREATE TABLE IF NOT EXISTS assessments.sync_days (
    workspace_id uuid NOT NULL REFERENCES assessments.workspaces ON DELETE CASCADE,
    subscription_id text NOT NULL,
    charge_date date NOT NULL,
    state text NOT NULL DEFAULT 'pending' CHECK (state IN ('pending','running','done','empty','failed')),
    blob_path text,
    rows bigint NOT NULL DEFAULT 0,
    effective_cost numeric,
    billed_cost numeric,
    currency text,
    bytes bigint NOT NULL DEFAULT 0,
    sha256 text,
    attempts integer NOT NULL DEFAULT 0,
    error text,
    report_seconds real,
    fetched_at timestamptz,
    query_total numeric,
    reconciled boolean,
    run_id uuid,
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (workspace_id, subscription_id, charge_date)
);

REVOKE ALL ON ALL TABLES IN SCHEMA assessments FROM PUBLIC;
