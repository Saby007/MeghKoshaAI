import asyncio
import json
from contextlib import asynccontextmanager
from datetime import date, timedelta
from pathlib import Path
from urllib.parse import urlsplit
from uuid import UUID

import asyncpg
import httpx
import pytest
from azure.core.exceptions import ClientAuthenticationError

import main
from jobs import assessment_task
from services import api_sync, arm_client, assessment_store, focus_uploads, report_snapshots, sql_metrics, target_connection
from services.assessment_settings import settings
from cost_details_fixture import FakeAzure, SUB, day_total

TODAY = date(2026, 3, 11)  # history ends on 2026-03-10 (n-1)


class MemoryStorage:
    def __init__(self):
        self.content = {}

    def get_blob_client(self, name):
        storage = self

        class Blob:
            async def upload_blob(self, data, overwrite=False, **kwargs):
                storage.content[name] = data.read()

            async def delete_blob(self, **kwargs):
                del storage.content[name]

            async def download_blob(self, **kwargs):
                class Downloader:
                    async def chunks(self):
                        yield storage.content[name]
                return Downloader()
        return Blob()

    async def list_blobs(self, name_starts_with=""):
        for name in sorted(storage_name for storage_name in self.content if storage_name.startswith(name_starts_with)):
            yield type("Listed", (), {"name": name})()


@pytest.mark.enable_socket
def test_first_load_from_azure_apis_with_visible_status_resume_failures_and_dashboard(monkeypatch, tmp_path):
    dsn = __import__("os").environ.get("ASSESSMENT_TEST_DSN")
    if not dsn:
        pytest.skip("Set ASSESSMENT_TEST_DSN to an isolated loopback meghkosha_test database.")
    target = urlsplit(dsn)
    if target.hostname not in {"127.0.0.1", "localhost", "::1"} or target.path != "/meghkosha_test":
        pytest.fail("Only a dedicated local meghkosha_test database is allowed.")
    monkeypatch.setenv("ASSESSMENT_MODE", "postgres")
    monkeypatch.setenv("ASSESSMENT_WORKER_PROCESS", "true")
    monkeypatch.setenv("SYNC_CHUNK_TARGET_ROWS", "8")  # 2 rows a day, so reports cover 4 days once the density is known
    settings.cache_clear()
    storage, azure = MemoryStorage(), FakeAzure()

    @asynccontextmanager
    async def container():
        yield storage

    async def token():
        return "synthetic-token"

    async def no_wait(seconds):
        azure.sleeps.append(seconds)

    async def no_archive(snapshot, **kwargs):
        return None

    async def empty(*args, **kwargs):
        return []

    async def none(*args, **kwargs):
        return {}

    async def passthrough(rows, *args, **kwargs):
        return rows

    monkeypatch.setattr(focus_uploads, "container", container)
    monkeypatch.setattr(target_connection, "access_token", token)
    monkeypatch.setattr(report_snapshots, "publish_snapshot", no_archive)
    monkeypatch.setattr(api_sync, "_http", azure.client)
    monkeypatch.setattr(api_sync, "_sleep", no_wait)
    monkeypatch.setattr(api_sync, "utc_today", lambda: TODAY)
    for name in ("query_resource_graph", "list_advisor_recommendations"):
        monkeypatch.setattr(arm_client, name, empty)
    monkeypatch.setattr(arm_client, "get_untagged_resource_counts", none)
    monkeypatch.setattr(sql_metrics, "enrich_sql_inventory", passthrough)

    async def exercise():
        db = await asyncpg.create_pool(dsn, min_size=1, max_size=8)

        async def pool(**kwargs):
            return db

        async def close():
            return None

        monkeypatch.setattr(assessment_store, "pool", pool)
        monkeypatch.setattr(assessment_store, "close", close)
        try:
            await db.execute((Path(__file__).parent.parent / "services" / "assessment_schema.sql").read_text())
            await db.execute("TRUNCATE assessments.workspaces,assessments.jobs,assessments.snapshots CASCADE")
            transport = httpx.ASGITransport(app=main.app)

            async def workspace_client():
                client = httpx.AsyncClient(transport=transport, base_url="https://sync.test")
                session = (await client.get("/api/session")).json()
                return client, session, {"X-CSRF-Token": session["csrfToken"]}

            async def connect(client, session, headers, *, credentials=True):
                response = await client.put("/api/admin/configuration", json={"subscriptionId": SUB}, headers=headers)
                assert response.status_code == 200, response.text
                if credentials:
                    revision = await db.fetchval(
                        "UPDATE assessments.workspaces SET configuration_revision=configuration_revision+1 "
                        "WHERE workspace_id=$1 RETURNING configuration_revision", UUID(session["userId"]))
                    await db.execute(
                        "INSERT INTO assessments.workspace_connections(workspace_id,revision,subscription_id,subscription_name,"
                        "target_tenant_id,client_id,secret_version) VALUES($1,$2,$3,'Synthetic subscription',$4,$5,'v1')",
                        UUID(session["userId"]), revision, SUB, "dddddddd-dddd-dddd-dddd-dddddddddddd",
                        "eeeeeeee-eeee-eeee-eeee-eeeeeeeeeeee")

            async def work(session):
                job = await assessment_store.claim()
                assert job is not None
                directory = tmp_path / str(job["job_id"])
                directory.mkdir()
                monkeypatch.setenv("ASSESSMENT_WORKSPACE", str(directory))
                await assessment_task.run(job["job_id"], job["lease_token"])
                return job["task_kind"]

            async def sync_status(client):
                response = await client.get("/api/admin/sync")
                assert response.status_code == 200, response.text
                return response.json()

            first, session, headers = await workspace_client()
            second, other_session, other_headers = await workspace_client()

            # Without credentials the load cannot start, and nothing is queued.
            await connect(first, session, headers, credentials=False)
            blocked = await first.post("/api/admin/sync", headers=headers)
            assert blocked.status_code == 409 and "Reader service principal" in blocked.text
            status = await sync_status(first)
            assert status["configured"] and not status["hasCredentials"] and status["run"] is None
            assert status["dashboard"]["ready"] is False

            # ---- first load: visible queue state, idempotent start, bounded history
            await connect(first, session, headers)
            assert (await first.post("/api/admin/sync", headers=headers, json={"historyDays": 3})).status_code == 422
            started = await first.post("/api/admin/sync", headers=headers, json={"historyDays": 10})
            assert started.status_code == 202, started.text
            run = started.json()["run"]
            assert run["status"] == "queued" and run["label"].startswith("Queued")
            assert run["window"] == {"start": "2026-03-01", "end": "2026-03-10", "days": 10}
            again = await first.post("/api/admin/sync", headers=headers, json={"historyDays": 10})
            assert again.json()["run"]["runId"] == run["runId"]
            assert await db.fetchval("SELECT count(*) FROM assessments.jobs WHERE task_kind='sync'") == 1

            assert await work(session) == "sync"
            status = await sync_status(first)
            run = status["run"]
            assert run["status"] == "building" and run["phase"] == "building"
            assert run["days"]["done"] == run["days"]["total"] == 10 and run["days"]["failed"] == 0
            assert run["rows"] == 20 and run["bytes"] > 0
            # a small first report measures the density, then reports grow to 4 days instead of one call per day
            assert azure.range_requests == [(date(2026, 3, 9), date(2026, 3, 10)), (date(2026, 3, 5), date(2026, 3, 8)),
                                            (date(2026, 3, 1), date(2026, 3, 4))]
            assert run["reconciledDays"] == 10 and run["mismatchedDays"] == 0
            assert run["capabilities"]["authentication"]["status"] == "ok"
            assert run["capabilities"]["costQuery"]["status"] == "ok"
            assert run["capabilities"]["inventory"] == {"status": "ok", "resources": 1234}
            assert run["progress"] == 90 and "Building the dashboard" in run["label"]
            assert len([name for name in storage.content if name.startswith("sync/")]) == 10
            assert status["dashboard"]["ready"] is False
            assert (await second.get("/api/admin/sync")).json()["run"] is None

            # ---- the existing report build produces the dashboard from the API data
            assert await work(session) == "assessment"
            status = await sync_status(first)
            assert status["run"]["status"] == "succeeded" and status["run"]["progress"] == 100
            assert status["dashboard"]["ready"] and status["dashboard"]["source"] == "api"
            assert status["dashboard"]["coverage"]["startDate"] == "2026-03-01"
            assert status["dashboard"]["coverage"]["endDate"] == "2026-03-10"
            assert status["dashboard"]["coverage"]["rowCount"] == 20
            response = await first.get(f"/api/report/latest?subscriptionId={SUB}&staleDays=90")
            assert response.status_code == 200, response.text
            report = response.json()["report"]
            assert report["executiveSummary"]["currentMonthlySpend"] == pytest.approx(10 * day_total(), abs=0.01)
            assert report["reportMetadata"]["source"] == "Azure Cost Management API"
            assert report["reportMetadata"]["uploadEnd"] == "2026-03-10"
            assert report["reportMetadata"]["enrichmentStatus"] in {"complete", "partial"}
            assert await db.fetchval("SELECT count(*) FROM assessments.uploads WHERE source='api'") == 1
            assert (await first.get("/api/admin/uploads")).json() == []

            # ---- a refresh slides the window one day and re-pulls only days that were not yet final
            old_blob = await db.fetchval(
                "SELECT blob_path FROM assessments.sync_days WHERE charge_date='2026-03-10' AND workspace_id=$1", UUID(session["userId"]))
            dropped_blob = await db.fetchval(
                "SELECT blob_path FROM assessments.sync_days WHERE charge_date='2026-03-01' AND workspace_id=$1", UUID(session["userId"]))
            assert old_blob in storage.content and dropped_blob in storage.content
            await db.execute(  # day 10 was fetched only a day after it ended, so it is still provisional
                "UPDATE assessments.sync_days SET fetched_at='2026-03-11T00:00:00+00' WHERE charge_date='2026-03-10' AND workspace_id=$1",
                UUID(session["userId"]))
            azure.scales[date(2026, 3, 10)] = 2.0
            azure.range_requests.clear()
            monkeypatch.setattr(api_sync, "utc_today", lambda: TODAY + timedelta(days=1))
            refresh = await first.post("/api/admin/sync", headers=headers, json={"historyDays": 10})
            assert refresh.json()["run"]["window"] == {"start": "2026-03-02", "end": "2026-03-11", "days": 10}
            assert await work(session) == "sync"
            assert azure.range_requests == [(date(2026, 3, 10), date(2026, 3, 11))]
            run = (await sync_status(first))["run"]
            assert run["days"]["done"] == 10 and run["reconciledDays"] == 10 and run["mismatchedDays"] == 0
            assert await work(session) == "assessment"
            monkeypatch.setattr(api_sync, "utc_today", lambda: TODAY)
            # retention: the day that left the window, the superseded copy of day 10 and the older dataset are gone
            assert await db.fetchval("SELECT count(*) FROM assessments.sync_days WHERE charge_date<'2026-03-02' AND workspace_id=$1",
                                     UUID(session["userId"])) == 0
            assert dropped_blob not in storage.content and old_blob not in storage.content
            assert await db.fetchval("SELECT count(*) FROM assessments.uploads WHERE source='api' AND workspace_id=$1",
                                     UUID(session["userId"])) == 1
            latest = (await first.get(f"/api/report/latest?subscriptionId={SUB}&staleDays=90")).json()["report"]
            assert latest["reportMetadata"]["uploadStart"] == "2026-03-02" and latest["reportMetadata"]["uploadEnd"] == "2026-03-11"
            assert latest["executiveSummary"]["currentMonthlySpend"] == pytest.approx(9 * day_total() + day_total(2.0), abs=0.01)

            # ---- resume: failed days are retried, finished days are not requested again
            third, third_session, third_headers = await workspace_client()
            await connect(third, third_session, third_headers)
            azure.range_requests.clear()
            azure.fail_days = {date(2026, 3, 3), date(2026, 3, 4)}
            assert (await third.post("/api/admin/sync", headers=third_headers, json={"historyDays": 10})).status_code == 202
            await work(third_session)
            run = (await sync_status(third))["run"]
            assert run["status"] == "failed" and run["error"]["code"] == "incomplete"
            assert "2 of 10 days" in run["error"]["message"] and "Resume" in run["error"]["message"]
            assert run["days"]["done"] == 8 and run["days"]["failed"] == 2
            assert {item["date"] for item in run["failedDays"]} == {"2026-03-03", "2026-03-04"}
            # a failing report is split until the bad days are isolated; healthy days are loaded by the smaller reports
            requested = azure.range_requests
            assert requested.count((date(2026, 3, 1), date(2026, 3, 4))) == 3
            assert requested.count((date(2026, 3, 3), date(2026, 3, 4))) == 3
            assert requested.count((date(2026, 3, 3), date(2026, 3, 3))) == 3
            assert requested.count((date(2026, 3, 4), date(2026, 3, 4))) == 3
            assert requested.count((date(2026, 3, 1), date(2026, 3, 2))) == 1 and (date(2026, 3, 9), date(2026, 3, 10)) in requested
            azure.fail_days = set()
            azure.range_requests.clear()
            azure.throttle_first = {date(2026, 3, 3)}
            await third.post("/api/admin/sync", headers=third_headers, json={"historyDays": 10})
            await work(third_session)
            run = (await sync_status(third))["run"]
            assert run["status"] == "building" and run["days"]["done"] == 10 and run["throttled"] == 1
            assert azure.range_requests == [(date(2026, 3, 3), date(2026, 3, 4))] * 2  # throttled once, then served
            await work(third_session)
            assert (await sync_status(third))["run"]["status"] == "succeeded"

            # ---- failures are explained, not hidden
            fourth, fourth_session, fourth_headers = await workspace_client()
            await connect(fourth, fourth_session, fourth_headers)

            async def blocked_token():
                raise ClientAuthenticationError("AADSTS53003: Access has been blocked by Conditional Access policies.")

            monkeypatch.setattr(target_connection, "access_token", blocked_token)
            azure.report_requests.clear()
            await fourth.post("/api/admin/sync", headers=fourth_headers, json={"historyDays": 10})
            await work(fourth_session)
            run = (await sync_status(fourth))["run"]
            assert run["status"] == "failed" and run["error"]["code"] == "authentication_failed"
            assert "AADSTS53003" in run["error"]["message"] and not azure.report_requests
            monkeypatch.setattr(target_connection, "access_token", token)

            azure.forbid_query = True
            await fourth.post("/api/admin/sync", headers=fourth_headers, json={"historyDays": 10})
            await work(fourth_session)
            run = (await sync_status(fourth))["run"]
            assert run["status"] == "failed" and run["error"]["code"] == "cost_forbidden"
            assert run["capabilities"]["costQuery"]["status"] == "failed" and "cost visibility" in run["error"]["message"]
            azure.forbid_query = False

            # ---- cancelling stops the run and its job
            await fourth.post("/api/admin/sync", headers=fourth_headers, json={"historyDays": 10})
            cancelled = (await fourth.post("/api/admin/sync/cancel", headers=fourth_headers)).json()["run"]
            assert cancelled["status"] == "cancelled"
            assert await assessment_store.claim() is None

            # ---- changing credentials cancels an active load
            await fourth.post("/api/admin/sync", headers=fourth_headers, json={"historyDays": 10})
            await fourth.put("/api/admin/configuration", json={"subscriptionId": SUB}, headers=fourth_headers)
            assert (await sync_status(fourth))["run"]["status"] == "cancelled"

            # ---- the daily refresh starts for workspaces whose last load is old enough, and only those
            monkeypatch.setenv("SYNC_AUTO_REFRESH_HOURS", "24")
            settings.cache_clear()
            assert await api_sync.enqueue_due_refreshes() == 0
            await db.execute(
                "UPDATE assessments.sync_runs SET completed_at=now()-interval '25 hours' WHERE status='succeeded' AND workspace_id=$1",
                UUID(session["userId"]))
            assert await api_sync.enqueue_due_refreshes() == 1
            assert await api_sync.enqueue_due_refreshes() == 0
            automatic = await db.fetchrow("SELECT automatic,subscription_id,workspace_id FROM assessments.sync_runs WHERE automatic")
            assert automatic["subscription_id"] == SUB and str(automatic["workspace_id"]) == session["userId"]

            # ---- secrets and signed links never reach status output
            serialized = json.dumps(await sync_status(first)) + json.dumps(await sync_status(third))
            assert "sig=" not in serialized and "synthetic-token" not in serialized
        finally:
            await db.close()
            settings.cache_clear()

    asyncio.run(exercise())
