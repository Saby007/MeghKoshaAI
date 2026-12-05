import asyncio
from datetime import date

import httpx
import pytest

from services.cost_details import CostDetailsClient, CostDetailsError
from cost_details_fixture import FakeAzure, SUB, csv_bytes, day_rows, day_total

DAY = date(2026, 3, 5)


async def token():
    return "synthetic-token"


async def no_wait(seconds):
    return None


def make(fake, **kwargs):
    http = fake.client()
    client = CostDetailsClient(token, http, sleep=no_wait, **kwargs)
    return client, http


def test_report_is_requested_polled_and_downloaded_without_a_bearer_token_on_the_blob(tmp_path):
    fake = FakeAzure()
    seen = []
    original = fake.handle

    def spy(request):
        seen.append((request.url.host, request.headers.get("authorization")))
        return original(request)

    fake.handle = spy

    async def run():
        client, http = make(fake)
        async with http:
            return await client.fetch_day(SUB, DAY, tmp_path), client.stats

    paths, stats = asyncio.run(run())
    assert [path.read_bytes() for path in paths] == [csv_bytes(day_rows(DAY))]
    assert stats.calls == 3 and stats.throttled == 0
    blob_calls = [auth for host, auth in seen if host.endswith(".blob.core.windows.net")]
    assert blob_calls == [None]
    assert all(auth == "Bearer synthetic-token" for host, auth in seen if host == "management.azure.com")


def test_throttling_is_retried_and_counted(tmp_path):
    fake = FakeAzure()
    fake.throttle_first.add(DAY)

    async def run():
        client, http = make(fake)
        async with http:
            await client.fetch_day(SUB, DAY, tmp_path)
            return client.stats

    stats = asyncio.run(run())
    assert stats.throttled == 1 and fake.report_requests[DAY] == 2


def test_persistent_throttling_waits_for_retry_after_then_gives_up_within_the_budget(tmp_path):
    fake = FakeAzure()
    fake.handle = lambda request: httpx.Response(429, headers={"Retry-After": "200"})
    waits = []

    async def record(seconds):
        waits.append(seconds)

    async def run():
        http = fake.client()
        client = CostDetailsClient(token, http, sleep=record, throttle_budget=1000)
        async with http:
            with pytest.raises(CostDetailsError) as caught:
                await client.fetch_day(SUB, DAY, tmp_path)
        return client.stats, caught.value

    stats, error = asyncio.run(run())
    assert error.code == "throttled" and error.retryable
    assert len(waits) == 4 and all(200 <= wait <= 201 for wait in waits) and stats.throttled == 5


def test_no_data_found_returns_no_files(tmp_path):
    fake = FakeAzure()
    fake.empty_days.add(DAY)

    async def run():
        client, http = make(fake)
        async with http:
            return await client.fetch_day(SUB, DAY, tmp_path)

    assert asyncio.run(run()) == []


@pytest.mark.parametrize("setup, code, retryable", [
    (lambda fake: setattr(fake, "forbid_reports", True), "forbidden", False),
    (lambda fake: fake.fail_days.add(DAY), "report_failed", True),
])
def test_failures_are_classified_so_only_transient_ones_are_retried(tmp_path, setup, code, retryable):
    fake = FakeAzure()
    setup(fake)

    async def run():
        client, http = make(fake)
        async with http:
            await client.fetch_day(SUB, DAY, tmp_path)

    with pytest.raises(CostDetailsError) as raised:
        asyncio.run(run())
    assert raised.value.code == code and raised.value.retryable is retryable
    assert "sig=" not in str(raised.value)


def test_links_outside_the_expected_microsoft_hosts_are_never_followed(tmp_path):
    def handler(request):
        if request.url.path.endswith("/generateCostDetailsReport"):
            return httpx.Response(202, headers={"Location": "https://evil.example/poll", "Retry-After": "1"})
        return httpx.Response(404)

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            await CostDetailsClient(token, http, sleep=no_wait).fetch_day(SUB, DAY, tmp_path)

    with pytest.raises(CostDetailsError) as raised:
        asyncio.run(run())
    assert raised.value.code == "unexpected_link"


def test_incomplete_downloads_are_retried_then_reported(tmp_path):
    fake = FakeAzure()
    original = fake.handle

    def short(request):
        response = original(request)
        return httpx.Response(200, content=response.content[:10]) if request.url.host.endswith(".blob.core.windows.net") else response

    fake.handle = short

    async def run():
        client, http = make(fake)
        async with http:
            await client.fetch_day(SUB, DAY, tmp_path)

    with pytest.raises(CostDetailsError) as raised:
        asyncio.run(run())
    assert raised.value.code == "download_incomplete" and raised.value.retryable


def test_daily_totals_come_from_the_query_api_and_long_ranges_are_chunked():
    fake = FakeAzure()
    requests = []
    original = fake.handle
    fake.handle = lambda request: (requests.append(request), original(request))[1]

    async def run():
        client, http = make(fake)
        async with http:
            return await client.daily_totals(SUB, date(2026, 1, 1), date(2026, 12, 31))

    totals = asyncio.run(run())
    assert len(totals) == 365 and totals[date(2026, 6, 1)] == (pytest.approx(day_total()), "USD")
    assert len([r for r in requests if r.url.path.endswith("/query")]) == 3


def test_query_denial_is_not_retried_and_inventory_count_is_read():
    fake = FakeAzure()
    fake.forbid_query = True

    async def run():
        client, http = make(fake)
        async with http:
            assert await client.resource_count(SUB) == 1234
            await client.daily_totals(SUB, DAY, DAY)

    with pytest.raises(CostDetailsError) as raised:
        asyncio.run(run())
    assert raised.value.code == "forbidden" and "cost visibility" in str(raised.value)


def test_inventory_count_accepts_both_resource_graph_result_shapes():
    def handler(request):
        return httpx.Response(200, json={"data": [{"count_": 7}]})

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            return await CostDetailsClient(token, http, sleep=no_wait).resource_count(SUB)

    assert asyncio.run(run()) == 7
