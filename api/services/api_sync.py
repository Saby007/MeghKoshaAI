"""Load cost data from the Azure Cost Details API, one day at a time, with durable and visible progress.

Each day becomes a gzip FOCUS file cached in private Blob Storage. When every day in the window is loaded, the
days are assembled into a dataset and handed to the existing report build, so the dashboard code is unchanged.
A day is final once it was fetched at least ``SETTLE_DAYS`` after it ended; newer days are refreshed on each run.
"""

import asyncio
import json
import logging
import os
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import UUID, uuid4

import asyncpg
import httpx
from azure.core.exceptions import AzureError, ClientAuthenticationError
from fastapi import HTTPException

from services import assessment_store, cost_convert, focus_uploads, target_connection, workspace
from services.assessment_settings import settings
from services.cost_details import CallStats, CostDetailsClient, CostDetailsError

logger = logging.getLogger(__name__)

ACTIVE = ("queued", "running", "building")
HISTORY_MIN, HISTORY_DEFAULT, HISTORY_MAX = 7, 90, 395
SETTLE_DAYS = 4
INITIAL_CHUNK_DAYS = 2  # a small first report measures how dense the data is
MAX_CHUNK_DAYS = 31  # Cost Details serves at most one month per report
STALE_DAYS = 90
_LOCK = 74027264

_LABELS = {
    "queued": "Queued; waiting for the background worker",
    "validating": "Checking access to the subscription",
    "planning": "Planning which days to load",
    "reconciling": "Cross-checking daily totals with the Cost Management query API",
    "assembling": "Preparing the dataset",
    "ready": "Ready",
}


class _RunFailure(RuntimeError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def utc_today() -> date:
    return datetime.now(timezone.utc).date()


async def _sleep(seconds: float) -> None:
    await asyncio.sleep(seconds)


def _http() -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=httpx.Timeout(60, connect=15), follow_redirects=False)


def plan_window(today: date, history_days: int) -> tuple[date, date]:
    """History ends yesterday (n-1) and covers ``history_days`` days."""
    end = today - timedelta(days=1)
    return end - timedelta(days=history_days - 1), end


def _plain(value):
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return float(value)
    return value


# ---------------------------------------------------------------- API side

async def _create_run(connection, workspace_id: UUID, subscription_id: str, revision: int,
                      history_days: int, *, automatic: bool) -> tuple[UUID, bool]:
    await connection.execute("SELECT pg_advisory_xact_lock($1)", _LOCK)
    existing = await connection.fetchval(
        "SELECT run_id FROM assessments.sync_runs WHERE workspace_id=$1 AND status=ANY($2::text[])",
        workspace_id, list(ACTIVE),
    )
    if existing:
        return existing, False
    start, end = plan_window(utc_today(), history_days)
    run_id, job_id = uuid4(), uuid4()
    await connection.execute(
        "INSERT INTO assessments.sync_runs(run_id,workspace_id,subscription_id,configuration_revision,history_days,"
        "window_start,window_end,automatic,days_total,job_id) VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9,$10)",
        run_id, workspace_id, subscription_id, revision, history_days, start, end, automatic, history_days, job_id,
    )
    await connection.execute(
        "INSERT INTO assessments.jobs(job_id,tenant_id,requested_by,scope_hash,subscription_ids,stale_days,status,"
        "task_kind,task_payload) VALUES($1,$2,$2,$3,$4::jsonb,$5,'queued','sync',$6::jsonb)",
        job_id, str(workspace_id), f"sync:{subscription_id}", json.dumps([subscription_id]), STALE_DAYS,
        json.dumps({"runId": str(run_id), "configurationRevision": revision}),
    )
    return run_id, True


async def start(history_days: int | None = None) -> dict:
    days = HISTORY_DEFAULT if history_days is None else history_days
    if not HISTORY_MIN <= days <= HISTORY_MAX:
        raise HTTPException(422, f"History must be between {HISTORY_MIN} and {HISTORY_MAX} days.")
    configuration = await target_connection.load()
    if configuration is None or not configuration.has_credentials:
        raise HTTPException(409, "Save the subscription and the Reader service principal in Admin before loading cost data.")
    db = await assessment_store.pool(for_read=False)
    async with db.acquire(timeout=10) as connection, connection.transaction():
        await _create_run(connection, UUID(workspace.namespace()), configuration.subscription_id,
                          configuration.revision, days, automatic=False)
    return await status()


async def cancel() -> dict:
    db = await assessment_store.pool(for_read=False)
    async with db.acquire(timeout=10) as connection, connection.transaction():
        rows = await connection.fetch(
            "UPDATE assessments.sync_runs SET status='cancelled',phase='cancelled',completed_at=now(),updated_at=now(),"
            "message='Cancelled by the operator.' WHERE workspace_id=$1 AND status=ANY($2::text[]) "
            "RETURNING job_id,build_job_id", UUID(workspace.namespace()), list(ACTIVE),
        )
        jobs = [value for row in rows for value in (row["job_id"], row["build_job_id"]) if value]
        if jobs:
            await connection.execute(
                "UPDATE assessments.jobs SET status='cancelled',phase='cancelled',completed_at=now() "
                "WHERE job_id=ANY($1::uuid[]) AND status IN ('queued','running')", jobs,
            )
    return await status()


async def _settle(db, run: dict) -> dict:
    """Move a run to its final state once the job(s) behind it have finished."""
    new = None
    if run["status"] in ("queued", "running") and run["job_id"]:
        job = await db.fetchrow("SELECT status,error_message FROM assessments.jobs WHERE job_id=$1", run["job_id"])
        if job and job["status"] in ("failed", "cancelled"):
            new = (job["status"], "worker_stopped" if job["status"] == "failed" else None,
                   job["error_message"] or "The background worker stopped before the load finished.")
    elif run["status"] == "building" and run["build_job_id"]:
        job = await db.fetchrow("SELECT status,error_message FROM assessments.jobs WHERE job_id=$1", run["build_job_id"])
        if job and job["status"] == "succeeded":
            new = ("succeeded", None, None)
        elif job and job["status"] in ("failed", "cancelled"):
            new = (job["status"], "build_failed", job["error_message"] or "Building the dashboard did not finish.")
    if new is None:
        return run
    state, code, message = new
    phase = "ready" if state == "succeeded" else run["phase"]
    await db.execute(
        "UPDATE assessments.sync_runs SET status=$2,phase=$3,error_code=$4,error_message=$5,completed_at=now(),"
        "updated_at=now() WHERE run_id=$1 AND status=$6", run["run_id"], state, phase, code, message, run["status"],
    )
    return {**run, "status": state, "phase": phase, "error_code": code, "error_message": message}


def _progress(run: dict) -> int:
    if run["status"] == "succeeded":
        return 100
    total = max(1, run["days_total"])
    return {
        "queued": 1, "validating": 3, "planning": 5,
        "cost": 6 + int(74 * min(run["days_done"], total) / total),
        "reconciling": 82, "assembling": 85,
    }.get(run["phase"], 90 if run["status"] == "building" else 0)


def _label(run: dict) -> str:
    if run["status"] == "building":
        return "Building the dashboard: analysing cost rows, inventory, Advisor and recommendations"
    if run["phase"] == "cost":
        return f"Loading cost data: {run['days_done']} of {run['days_total']} days"
    if run["status"] == "failed":
        return "Failed"
    if run["status"] == "cancelled":
        return "Cancelled"
    return _LABELS.get(run["phase"], run["phase"])


async def _describe(db, run: dict) -> dict:
    run = await _settle(db, dict(run))
    scope = (run["workspace_id"], run["subscription_id"], run["window_start"], run["window_end"])
    counts = {row["state"]: row["n"] for row in await db.fetch(
        "SELECT state,count(*) AS n FROM assessments.sync_days WHERE workspace_id=$1 AND subscription_id=$2 "
        "AND charge_date BETWEEN $3 AND $4 GROUP BY state", *scope)}
    recent = await db.fetch(
        "SELECT charge_date,state,rows,report_seconds,error FROM assessments.sync_days WHERE workspace_id=$1 "
        "AND subscription_id=$2 AND charge_date BETWEEN $3 AND $4 AND state IN ('done','empty','failed','running') "
        "ORDER BY updated_at DESC LIMIT 8", *scope)
    failed = await db.fetch(
        "SELECT charge_date,error FROM assessments.sync_days WHERE workspace_id=$1 AND subscription_id=$2 "
        "AND charge_date BETWEEN $3 AND $4 AND state='failed' ORDER BY charge_date DESC LIMIT 5", *scope)
    average = await db.fetchval(
        "SELECT avg(report_seconds) FROM assessments.sync_days WHERE run_id=$1 AND state='done' AND report_seconds IS NOT NULL",
        run["run_id"])
    remaining = max(0, run["days_total"] - run["days_done"])
    eta = int(average * remaining / settings().sync_concurrency) if average and run["phase"] == "cost" and remaining else None
    return {
        "runId": str(run["run_id"]), "status": run["status"], "phase": run["phase"],
        "label": _label(run), "progress": _progress(run), "automatic": run["automatic"],
        "createdAt": _plain(run["created_at"]), "startedAt": _plain(run["started_at"]),
        "completedAt": _plain(run["completed_at"]), "updatedAt": _plain(run["updated_at"]),
        "window": {"start": _plain(run["window_start"]), "end": _plain(run["window_end"]), "days": run["history_days"]},
        "dataThrough": _plain(run["window_end"]), "provisionalDays": settings().sync_provisional_days,
        "days": {"total": run["days_total"], "done": run["days_done"], "failed": run["days_failed"],
                 "empty": counts.get("empty", 0), "running": counts.get("running", 0), "pending": counts.get("pending", 0)},
        "rows": run["rows_loaded"], "bytes": run["bytes_downloaded"], "apiCalls": run["api_calls"],
        "throttled": run["throttled"], "reconciledDays": run["reconciled_days"],
        "mismatchedDays": run["mismatched_days"], "etaSeconds": eta,
        "capabilities": json.loads(run["capabilities"]) if run["capabilities"] else None,
        "message": run["message"],
        "error": {"code": run["error_code"], "message": run["error_message"]} if run["error_message"] else None,
        "recentDays": [{"date": _plain(r["charge_date"]), "state": r["state"], "rows": r["rows"],
                        "seconds": r["report_seconds"], "error": r["error"]} for r in recent],
        "failedDays": [{"date": _plain(r["charge_date"]), "error": r["error"]} for r in failed],
    }


async def status() -> dict:
    ws = UUID(workspace.namespace())
    db = await assessment_store.pool(for_read=False)
    connection = await target_connection.load(required=False)
    run = await db.fetchrow("SELECT * FROM assessments.sync_runs WHERE workspace_id=$1 ORDER BY created_at DESC LIMIT 1", ws)
    dashboard = await db.fetchrow(
        "SELECT w.active_dataset,u.source,u.coverage FROM assessments.workspaces w "
        "LEFT JOIN assessments.uploads u ON u.dataset_id=w.active_dataset WHERE w.workspace_id=$1", ws)
    return {
        "configured": connection is not None,
        "hasCredentials": bool(connection and connection.has_credentials),
        "subscriptionId": connection.subscription_id if connection else None,
        "historyDays": {"default": HISTORY_DEFAULT, "min": HISTORY_MIN, "max": HISTORY_MAX},
        "run": await _describe(db, run) if run else None,
        "dashboard": {
            "ready": bool(dashboard and dashboard["active_dataset"]),
            "source": dashboard["source"] if dashboard and dashboard["active_dataset"] else None,
            "coverage": json.loads(dashboard["coverage"]) if dashboard and dashboard["coverage"] else None,
        },
    }


# ------------------------------------------------------------- worker side

@dataclass
class _Counters:
    done: int = 0
    failed: int = 0
    rows: int = 0
    bytes: int = 0


class _Runner:
    def __init__(self, job, run: dict, http: httpx.AsyncClient):
        self.job, self.run = job, run
        self.workspace_id: UUID = run["workspace_id"]
        self.subscription = run["subscription_id"]
        self.start, self.end = run["window_start"], run["window_end"]
        self.stats = CallStats()
        self.client = CostDetailsClient(target_connection.access_token, http, self.stats, sleep=lambda seconds: _sleep(seconds))
        self.count = _Counters()
        self.fatal: CostDetailsError | None = None
        self.cancelled = False
        self.errors: dict[date, str] = {}
        self.consecutive_failures = 0
        self.rows_per_day: float | None = None
        self.todo: list[date] = []
        self.retry_chunks: list[list[date]] = []

    async def _db(self):
        return await assessment_store.pool(for_read=False)

    async def _set(self, **fields) -> None:
        columns = ", ".join(f"{name}=${index}" for index, name in enumerate(fields, start=2))
        await (await self._db()).execute(
            f"UPDATE assessments.sync_runs SET {columns},updated_at=now() WHERE run_id=$1 AND status<>'cancelled'",
            self.run["run_id"], *fields.values(),
        )

    async def _phase(self, phase: str, **fields) -> None:
        await self._set(status="running", phase=phase, **fields)

    async def _check_cancelled(self) -> bool:
        state = await (await self._db()).fetchval("SELECT status FROM assessments.sync_runs WHERE run_id=$1", self.run["run_id"])
        self.cancelled = state == "cancelled"
        return self.cancelled

    async def _progress(self) -> None:
        await self._set(days_done=self.count.done, days_failed=self.count.failed, rows_loaded=self.count.rows,
                        bytes_downloaded=self.count.bytes, api_calls=self.stats.calls, throttled=self.stats.throttled)

    # -- access probe
    async def validate(self) -> None:
        await self._phase("validating", started_at=self.run["started_at"] or datetime.now(timezone.utc))
        capabilities: dict[str, dict] = {}
        try:
            await target_connection.access_token()
            capabilities["authentication"] = {"status": "ok"}
        except ClientAuthenticationError as failure:
            detail = target_connection._azure_error_summary(failure).strip()
            raise _RunFailure("authentication_failed",
                              f"The service principal could not sign in.{(' ' + detail) if detail else ''} "
                              "Verify the credentials and any Conditional Access policy that applies to the principal.") from None
        except target_connection.EnrichmentNotConfigured as failure:
            raise _RunFailure("not_configured", str(failure)) from None
        try:
            info = await self.client.subscription(self.subscription)
            capabilities["subscription"] = {"status": "ok", "name": info.get("displayName")}
        except CostDetailsError as failure:
            raise _RunFailure("subscription_unreadable", f"The service principal cannot read the subscription. {failure}") from None
        try:
            await self.client.daily_totals(self.subscription, self.end, self.end)
            capabilities["costQuery"] = {"status": "ok"}
        except CostDetailsError as failure:
            capabilities["costQuery"] = {"status": "failed", "detail": str(failure)}
            await self._set(capabilities=json.dumps(capabilities))
            raise _RunFailure(f"cost_{failure.code}", str(failure)) from None
        try:
            capabilities["inventory"] = {"status": "ok", "resources": await self.client.resource_count(self.subscription)}
        except CostDetailsError as failure:
            capabilities["inventory"] = {"status": "unavailable", "detail": str(failure)}
        await self._set(capabilities=json.dumps(capabilities), api_calls=self.stats.calls)

    # -- cost days
    async def plan(self) -> list[date]:
        await self._phase("planning")
        db = await self._db()
        existing = {row["charge_date"]: row for row in await db.fetch(
            "SELECT * FROM assessments.sync_days WHERE workspace_id=$1 AND subscription_id=$2 AND charge_date BETWEEN $3 AND $4",
            self.workspace_id, self.subscription, self.start, self.end)}
        todo: list[date] = []
        total = (self.end - self.start).days + 1
        known = [row["rows"] for row in existing.values() if row["rows"]]
        if known:
            self.rows_per_day = float(max(known))
        for offset in range(total):
            day = self.end - timedelta(days=offset)
            row = existing.get(day)
            if row is not None and row["blob_path"]:
                self.count.rows += row["rows"]
                self.count.bytes += row["bytes"]
            final = (row is not None and row["state"] in ("done", "empty") and row["fetched_at"] is not None
                     and row["fetched_at"].date() >= day + timedelta(days=SETTLE_DAYS))
            if final:
                self.count.done += 1
            else:
                todo.append(day)
        await db.executemany(
            "INSERT INTO assessments.sync_days(workspace_id,subscription_id,charge_date,state,run_id) "
            "VALUES($1,$2,$3,'pending',$4) ON CONFLICT (workspace_id,subscription_id,charge_date) "
            "DO UPDATE SET run_id=$4, state=CASE WHEN assessments.sync_days.blob_path IS NULL THEN 'pending' "
            "ELSE assessments.sync_days.state END",
            [(self.workspace_id, self.subscription, day, self.run["run_id"]) for day in todo],
        )
        await self._set(days_total=total, window_start=self.start, window_end=self.end)
        await self._progress()
        return todo

    async def _store(self, converted: cost_convert.ConvertedDay, day: date) -> str:
        name = f"sync/{self.workspace_id}/{self.subscription}/{day.isoformat()}/{converted.sha256[:24]}.csv.gz"
        async with focus_uploads.container() as storage:
            with converted.path.open("rb") as stream:
                await storage.get_blob_client(name).upload_blob(stream, overwrite=True)
        return name

    async def _record(self, day: date, state: str, **fields) -> None:
        columns = ["state"] + list(fields)
        assignments = ", ".join(f"{name}=${index}" for index, name in enumerate(columns, start=5))
        await (await self._db()).execute(
            f"UPDATE assessments.sync_days SET {assignments},updated_at=now() "
            "WHERE workspace_id=$1 AND subscription_id=$2 AND charge_date=$3 AND run_id=$4",
            self.workspace_id, self.subscription, day, self.run["run_id"], state, *fields.values(),
        )

    # -- adaptive chunks: a report covers several days when each day is small, one or two days when it is large
    def _chunk_days(self) -> int:
        if self.rows_per_day is None:
            return INITIAL_CHUNK_DAYS
        return max(1, min(MAX_CHUNK_DAYS, int(settings().sync_chunk_rows // max(1, self.rows_per_day))))

    def _next_chunk(self) -> list[date] | None:
        """Newest-first run of consecutive days; the size follows the rows per day seen so far."""
        if self.retry_chunks:
            return self.retry_chunks.pop(0)
        if not self.todo:
            return None
        size = self._chunk_days()
        chunk = [self.todo.pop(0)]
        while self.todo and len(chunk) < size and self.todo[0] == chunk[-1] - timedelta(days=1):
            chunk.append(self.todo.pop(0))
        return chunk

    async def _reset(self, days: list[date]) -> None:
        await (await self._db()).execute(
            "UPDATE assessments.sync_days SET state=CASE WHEN blob_path IS NULL THEN 'pending' ELSE 'done' END,updated_at=now() "
            "WHERE workspace_id=$1 AND subscription_id=$2 AND charge_date=ANY($3::date[]) AND run_id=$4 AND state='running'",
            self.workspace_id, self.subscription, days, self.run["run_id"])

    async def _load_chunk(self, chunk: list[date], work: Path) -> None:
        if await self._check_cancelled():
            return
        start, end = min(chunk), max(chunk)
        db = await self._db()
        previous = {row["charge_date"]: row for row in await db.fetch(
            "SELECT charge_date,blob_path,rows,bytes FROM assessments.sync_days WHERE workspace_id=$1 AND subscription_id=$2 "
            "AND charge_date=ANY($3::date[])", self.workspace_id, self.subscription, chunk)}
        await db.execute(
            "UPDATE assessments.sync_days SET state='running',attempts=attempts+1,updated_at=now() "
            "WHERE workspace_id=$1 AND subscription_id=$2 AND charge_date=ANY($3::date[]) AND run_id=$4",
            self.workspace_id, self.subscription, chunk, self.run["run_id"])
        started = time.monotonic()
        failure: str | None = None
        for attempt in range(1, 4):
            try:
                with TemporaryDirectory(dir=work) as scratch:
                    folder = Path(scratch)
                    parts = await self.client.fetch_range(self.subscription, start, end, folder)
                    seconds = time.monotonic() - started
                    converted = {} if not parts else await asyncio.to_thread(
                        cost_convert.convert_range, parts, lambda day: folder / f"focus-{day}.csv.gz",
                        start=start, end=end, subscription_id=self.subscription)
                    stored = {day: await self._store(item, day) for day, item in converted.items() if item.rows}
                now = datetime.now(timezone.utc)
                for day in chunk:
                    item = converted.get(day)
                    if item is None or not item.rows:
                        await self._record(day, "empty", rows=0, bytes=0, fetched_at=now, report_seconds=seconds / len(chunk),
                                           error=None, blob_path=None)
                        self._finish(previous.get(day), 0, 0)
                        continue
                    await self._record(
                        day, "done", blob_path=stored[day], rows=item.rows, effective_cost=item.effective_cost,
                        billed_cost=item.billed_cost, currency=item.currency, bytes=item.size, sha256=item.sha256,
                        fetched_at=now, report_seconds=seconds / len(chunk), error=None)
                    self._finish(previous.get(day), item.rows, item.size)
                loaded = sum(item.rows for item in converted.values())
                self.rows_per_day = max(self.rows_per_day or 0, loaded / len(chunk))
                self.consecutive_failures = 0
                return
            except CostDetailsError as error:
                if not error.retryable:
                    self.fatal = error
                    await self._reset(chunk)
                    return
                failure = str(error)
                await _sleep(min(60, 10 * attempt))
            except cost_convert.CostDetailsFormatError as error:
                failure = str(error)
                break
        if len(chunk) > 1:  # isolate the problem by asking for smaller ranges
            middle = len(chunk) // 2
            self.retry_chunks.extend([chunk[:middle], chunk[middle:]])
            await self._reset(chunk)
            return
        await self._fail_day(chunk[0], previous.get(chunk[0]), failure or "The day could not be loaded.")

    async def _worker(self, work: Path) -> None:
        while not (self.fatal or self.cancelled):
            chunk = self._next_chunk()
            if chunk is None:
                return
            await self._load_chunk(chunk, work)
            await self._progress()
            if self.consecutive_failures >= 5 and not self.fatal:
                self.fatal = CostDetailsError(
                    "repeated_failures",
                    "Five days in a row could not be loaded: " + next(reversed(self.errors.values()), "unknown error"))

    def _finish(self, previous, rows: int, size: int) -> None:
        had_data = previous is not None and bool(previous["blob_path"])
        self.count.rows += rows - (previous["rows"] if had_data else 0)
        self.count.bytes += size - (previous["bytes"] if had_data else 0)
        self.count.done += 1

    async def _fail_day(self, day: date, previous, message: str) -> None:
        self.consecutive_failures += 1
        if previous is not None and previous["blob_path"]:
            await self._record(day, "done", error=f"Refresh failed; the earlier copy is kept. {message}"[:500])
            self.count.done += 1
            return
        self.errors[day] = message
        self.count.failed += 1
        await self._record(day, "failed", error=message[:500])

    async def load_days(self, todo: list[date]) -> None:
        await self._phase("cost")
        if not todo:
            return
        self.todo, self.retry_chunks = list(todo), []
        work = Path(os.environ.get("ASSESSMENT_WORKSPACE") or ".")
        workers = [asyncio.create_task(self._worker(work)) for _ in range(settings().sync_concurrency)]
        try:
            await asyncio.gather(*workers)
        finally:
            for task in workers:
                task.cancel()
            await asyncio.gather(*workers, return_exceptions=True)
            await self._release_running()
        await self._progress()

    async def _release_running(self) -> None:
        await (await self._db()).execute(
            "UPDATE assessments.sync_days SET state=CASE WHEN blob_path IS NULL THEN 'pending' ELSE 'done' END "
            "WHERE run_id=$1 AND state='running'", self.run["run_id"])

    # -- cross-check and hand-off
    async def reconcile(self) -> None:
        await self._phase("reconciling")
        db = await self._db()
        try:
            totals = await self.client.daily_totals(self.subscription, self.start, self.end)
        except CostDetailsError as failure:
            await self._set(message=f"The daily cross-check was skipped: {failure}")
            return
        rows = await db.fetch(
            "SELECT charge_date,effective_cost FROM assessments.sync_days WHERE workspace_id=$1 AND subscription_id=$2 "
            "AND charge_date BETWEEN $3 AND $4 AND state='done'", self.workspace_id, self.subscription, self.start, self.end)
        matched = mismatched = 0
        updates = []
        for row in rows:
            expected = Decimal(str(totals.get(row["charge_date"], (0.0, ""))[0]))
            ok = abs(row["effective_cost"] - expected) <= max(Decimal("0.05"), abs(expected) * Decimal("0.005"))
            matched += ok
            mismatched += not ok
            updates.append((self.workspace_id, self.subscription, row["charge_date"], expected, ok))
        await db.executemany(
            "UPDATE assessments.sync_days SET query_total=$4,reconciled=$5 WHERE workspace_id=$1 AND subscription_id=$2 AND charge_date=$3",
            updates)
        await self._set(reconciled_days=matched, mismatched_days=mismatched)

    async def assemble(self) -> None:
        await self._phase("assembling")
        db = await self._db()
        days = await db.fetch(
            "SELECT charge_date,blob_path,bytes,sha256 FROM assessments.sync_days WHERE workspace_id=$1 AND subscription_id=$2 "
            "AND charge_date BETWEEN $3 AND $4 AND state='done' AND blob_path IS NOT NULL ORDER BY charge_date",
            self.workspace_id, self.subscription, self.start, self.end)
        if not days:
            raise _RunFailure("no_cost_data", "Azure returned no cost data for this subscription in the selected window.")
        dataset_id = uuid4()
        async with db.acquire(timeout=10) as connection, connection.transaction():
            await connection.execute(
                "INSERT INTO assessments.uploads(dataset_id,workspace_id,subscription_id,status,source) VALUES($1,$2,$3,'queued','api')",
                dataset_id, self.workspace_id, self.subscription)
            await connection.executemany(
                "INSERT INTO assessments.upload_files(file_id,dataset_id,ordinal,name,total_bytes,received_bytes,sha256,blob_path) "
                "VALUES($1,$2,$3,$4,$5,$5,$6,$7)",
                [(uuid4(), dataset_id, ordinal, f"costdetails-{row['charge_date'].isoformat()}.csv.gz", row["bytes"],
                  row["sha256"], row["blob_path"]) for ordinal, row in enumerate(days)])
        build = await assessment_store.enqueue(
            str(self.workspace_id), str(self.workspace_id), [self.subscription], STALE_DAYS,
            task_payload={"datasetId": str(dataset_id), "configurationRevision": self.run["configuration_revision"]},
            replace_active=True,
        )
        await self._set(status="building", phase="building", dataset_id=dataset_id, build_job_id=UUID(build["jobId"]),
                        message=None)
        await prune(self.workspace_id, self.subscription, self.start, dataset_id)

    async def execute(self) -> None:
        await self.validate()
        todo = await self.plan()
        await self.load_days(todo)
        if self.cancelled:
            return
        if self.fatal:
            raise _RunFailure(f"cost_{self.fatal.code}" if not self.fatal.code.startswith("cost_") else self.fatal.code, str(self.fatal))
        if self.count.failed:
            first = next(iter(self.errors.values()), "unknown error")
            raise _RunFailure("incomplete", f"{self.count.failed} of {self.run['days_total']} days could not be loaded "
                              f"(first error: {first}). Select Resume to retry only those days.")
        await self.reconcile()
        await self.assemble()


async def prune(workspace_id: UUID, subscription: str, start: date, keep_dataset: UUID) -> None:
    """Keep only the sliding window: drop older day rows, older datasets and files nothing references."""
    db = await assessment_store.pool(for_read=False)
    try:
        await db.execute("DELETE FROM assessments.sync_days WHERE workspace_id=$1 AND subscription_id=$2 AND charge_date<$3",
                         workspace_id, subscription, start)
        await db.execute(
            "DELETE FROM assessments.uploads WHERE workspace_id=$1 AND source='api' AND dataset_id<>$2 "
            "AND status IN ('ready','failed') AND dataset_id IS DISTINCT FROM "
            "(SELECT active_dataset FROM assessments.workspaces WHERE workspace_id=$1)", workspace_id, keep_dataset)
        referenced = {row["blob_path"] for row in await db.fetch(
            "SELECT blob_path FROM assessments.sync_days WHERE workspace_id=$1 AND subscription_id=$2 AND blob_path IS NOT NULL "
            "UNION SELECT f.blob_path FROM assessments.upload_files f JOIN assessments.uploads u USING (dataset_id) "
            "WHERE u.workspace_id=$1 AND f.blob_path IS NOT NULL", workspace_id, subscription)}
        async with focus_uploads.container() as storage:
            stale = [blob.name async for blob in storage.list_blobs(name_starts_with=f"sync/{workspace_id}/{subscription}/")
                     if blob.name not in referenced]
            for name in stale:
                await storage.get_blob_client(name).delete_blob()
    except (AzureError, asyncpg.PostgresError, OSError):
        logger.warning("Cleanup of cost days outside the window was skipped", exc_info=True)


async def prune_after_publish(dataset_id: UUID) -> None:
    """Once a dataset is the active one, the files of the previous dataset are no longer needed."""
    run = await (await assessment_store.pool(for_read=False)).fetchrow(
        "SELECT workspace_id,subscription_id,window_start FROM assessments.sync_runs WHERE dataset_id=$1", dataset_id)
    if run is not None:
        await prune(run["workspace_id"], run["subscription_id"], run["window_start"], dataset_id)


async def run_job(job) -> None:
    """Runs inside the supervised worker process, within the workspace's target-connection context."""
    payload = json.loads(job["task_payload"])
    db = await assessment_store.pool(for_read=False)
    row = await db.fetchrow("SELECT * FROM assessments.sync_runs WHERE run_id=$1", UUID(payload["runId"]))
    if row is None or row["status"] in ("cancelled", "succeeded"):
        return
    async with _http() as http:
        runner = _Runner(job, dict(row), http)
        try:
            await runner.execute()
        except _RunFailure as failure:
            await _fail_run(db, job, row, runner, failure)
            return
        except (KeyError, IndexError, TypeError, ValueError, AttributeError, httpx.HTTPError) as unexpected:
            # A response shape or value we did not anticipate: show a useful message instead of a bare exception text.
            logger.exception("Cost load %s hit an unexpected response", row["run_id"])
            await _fail_run(db, job, row, runner, _RunFailure(
                "unexpected_response",
                f"Azure returned something the load did not expect ({type(unexpected).__name__}). "
                "The worker log has the details; select Start again to retry."))
            return
    await db.execute(
        "UPDATE assessments.jobs SET status='succeeded',phase='completed',completed_at=now(),lease_until=NULL "
        "WHERE job_id=$1 AND lease_token=$2 AND status='running'", job["job_id"], job["lease_token"])


async def _fail_run(db, job, row, runner: "_Runner", failure: _RunFailure) -> None:
    logger.warning("Cost load %s failed (%s)", row["run_id"], failure.code)
    await db.execute(
        "UPDATE assessments.sync_runs SET status='failed',error_code=$2,error_message=$3,completed_at=now(),"
        "updated_at=now(),api_calls=$4,throttled=$5 WHERE run_id=$1 AND status<>'cancelled'",
        row["run_id"], failure.code, str(failure)[:1000], runner.stats.calls, runner.stats.throttled)
    await assessment_store.fail(job["job_id"], job["lease_token"], str(failure), retryable=False, code=failure.code)


# --------------------------------------------------------------- scheduler

async def enqueue_due_refreshes() -> int:
    """Start the daily refresh for workspaces whose last load finished more than the configured interval ago."""
    hours = settings().sync_auto_refresh_hours
    if not hours:
        return 0
    db = await assessment_store.pool(for_read=False)
    for run in await db.fetch("SELECT * FROM assessments.sync_runs WHERE status=ANY($1::text[])", list(ACTIVE)):
        await _settle(db, dict(run))
    latest = await db.fetch(
        "SELECT DISTINCT ON (r.workspace_id) r.*,w.configuration_revision AS current_revision FROM assessments.sync_runs r "
        "JOIN assessments.workspaces w ON w.workspace_id=r.workspace_id AND w.expires_at>now() "
        "ORDER BY r.workspace_id, r.created_at DESC")
    cutoff = datetime.now(timezone.utc) - timedelta(hours=hours)
    started = 0
    for row in latest:
        if (row["status"] != "succeeded" or row["completed_at"] is None or row["completed_at"] > cutoff
                or row["configuration_revision"] != row["current_revision"]):
            continue
        async with db.acquire(timeout=10) as connection, connection.transaction():
            _, created = await _create_run(connection, row["workspace_id"], row["subscription_id"],
                                           row["configuration_revision"], row["history_days"], automatic=True)
        started += created
    return started
