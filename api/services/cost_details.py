"""Read-only Cost Management client: Cost Details reports (async), daily Query API totals, subscription probes.

Only the Reader-allowed operations are issued. Operation and download URLs carry signed tokens, so they are
never logged or included in error messages.
"""

import asyncio
import logging
import os
import random
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from urllib.parse import urlsplit

import httpx

logger = logging.getLogger(__name__)

MANAGEMENT = "https://management.azure.com"
COST_API_VERSION = "2025-03-01"
_RETRY_STATUS = {408, 500, 502, 503, 504}
_BLOB_SUFFIXES = (".blob.core.windows.net",)


class CostDetailsError(RuntimeError):
    """``retryable`` errors are worth repeating for the same day; the others stop the whole load."""

    def __init__(self, code: str, message: str, *, retryable: bool = False):
        super().__init__(message)
        self.code = code
        self.retryable = retryable


@dataclass
class CallStats:
    calls: int = 0
    throttled: int = 0


def _error_detail(response: httpx.Response) -> tuple[str, str]:
    try:
        error = response.json().get("error", {})
        return str(error.get("code") or ""), str(error.get("message") or "")[:400]
    except (ValueError, AttributeError):
        return "", ""


def _retry_after(response: httpx.Response, default: float) -> float:
    for header in ("Retry-After", "x-ms-ratelimit-microsoft.costmanagement-qpu-retry-after"):
        try:
            return min(max(float(response.headers[header]), 1.0), 300.0)
        except (KeyError, ValueError):
            continue
    return default


def _blob_hosts() -> tuple[str, ...]:
    extra = tuple(item.strip().lower() for item in os.environ.get("COST_DETAILS_BLOB_SUFFIXES", "").split(",") if item.strip())
    return _BLOB_SUFFIXES + extra


def _checked_url(url: str, *, hosts: tuple[str, ...]) -> str:
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if parts.scheme != "https" or not any(host == item.lstrip(".") or host.endswith(item) for item in hosts):
        raise CostDetailsError("unexpected_link", "Azure returned a link outside the expected Microsoft hosts; it was not followed.")
    return url


class CostDetailsClient:
    def __init__(
        self, token: Callable[[], Awaitable[str]], http: httpx.AsyncClient, stats: CallStats | None = None, *,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep, poll_timeout: float = 1800.0, throttle_budget: float = 1800.0,
    ):
        self._token, self._http, self.stats = token, http, stats or CallStats()
        self._sleep, self._poll_timeout, self._throttle_budget = sleep, poll_timeout, throttle_budget

    async def _send(self, method: str, url: str, *, authorized: bool = True, attempts: int = 6, **kwargs) -> httpx.Response:
        """Retry transient failures; throttling (429) is waited out against a time budget rather than an attempt count."""
        backoff, failures, throttled_for = 2.0, 0, 0.0
        while True:
            headers = {"Authorization": f"Bearer {await self._token()}"} if authorized else {}
            self.stats.calls += 1
            try:
                response = await self._http.request(method, url, headers=headers, **kwargs)
            except (httpx.TransportError, httpx.TimeoutException):
                failures += 1
                if failures >= attempts:
                    raise CostDetailsError("network", "Azure could not be reached. Check outbound access and retry.", retryable=True) from None
                await self._sleep(backoff + random.uniform(0, 1))
                backoff = min(backoff * 2, 60)
                continue
            if response.status_code == 429:
                self.stats.throttled += 1
                delay = _retry_after(response, max(backoff, 10.0)) + random.uniform(0, 1)
                if throttled_for + delay > self._throttle_budget:
                    raise CostDetailsError("throttled", "Azure Cost Management is throttling requests; the load will resume.", retryable=True)
                throttled_for += delay
                await self._sleep(delay)
                backoff = min(backoff * 2, 120)
                continue
            if response.status_code in _RETRY_STATUS:
                failures += 1
                if failures >= attempts:
                    return response
                await self._sleep(_retry_after(response, backoff) + random.uniform(0, 1))
                backoff = min(backoff * 2, 60)
                continue
            return response

    @staticmethod
    def _raise_for(response: httpx.Response, what: str) -> None:
        if response.is_success:
            return
        code, message = _error_detail(response)
        if response.status_code == 401:
            raise CostDetailsError("unauthorized", f"Azure rejected the service principal's token for {what}. {message}".strip())
        if response.status_code == 403:
            raise CostDetailsError(
                "forbidden", f"The service principal cannot read cost data ({code or 'forbidden'}). Reader on the subscription "
                "and cost visibility for subscription users must both be enabled. " + message)
        if response.status_code in _RETRY_STATUS:
            raise CostDetailsError("azure_error", f"Azure returned HTTP {response.status_code} for {what}.", retryable=True)
        raise CostDetailsError(code or f"http_{response.status_code}", f"{what} was rejected: {message or response.status_code}")

    async def fetch_day(self, subscription_id: str, day: date, directory: Path) -> list[Path]:
        return await self.fetch_range(subscription_id, day, day, directory)

    async def fetch_range(self, subscription_id: str, start: date, end: date, directory: Path) -> list[Path]:
        """Generate, poll and download the amortized Cost Details report for ``start``..``end`` (at most one month)."""
        url = f"{MANAGEMENT}/subscriptions/{subscription_id}/providers/Microsoft.CostManagement/generateCostDetailsReport?api-version={COST_API_VERSION}"
        body = {"metric": "AmortizedCost", "timePeriod": {"start": start.isoformat(), "end": end.isoformat()}}
        response = await self._send("POST", url, json=body)
        self._raise_for(response, "the cost report request")
        result = response.json() if response.status_code == 200 and response.content else None
        if result is None:
            location = response.headers.get("Location")
            if not location:
                raise CostDetailsError("no_location", "Azure accepted the report request but returned no status link.", retryable=True)
            result = await self._poll(_checked_url(location, hosts=("management.azure.com",)), _retry_after(response, 20.0))
        if result.get("status") == "NoDataFound":
            return []
        return await self._download(result["manifest"], directory, start)

    async def _poll(self, location: str, delay: float) -> dict:
        deadline = time.monotonic() + self._poll_timeout
        while True:
            await self._sleep(min(max(delay, 3.0), 120.0))
            response = await self._send("GET", location)
            self._raise_for(response, "the cost report status")
            if response.status_code == 202:
                delay = _retry_after(response, delay)
            else:
                payload = response.json()
                status = payload.get("status")
                if status in {"Completed", "NoDataFound"}:
                    return payload
                if status in {"Failed", "Canceled", "Cancelled"}:
                    raise CostDetailsError("report_failed", f"Azure could not generate the cost report ({status}).", retryable=True)
                delay = _retry_after(response, delay)
            if time.monotonic() > deadline:
                raise CostDetailsError("report_timeout", "Azure took too long to generate the cost report.", retryable=True)

    async def _download(self, manifest: dict, directory: Path, day: date) -> list[Path]:
        blobs = manifest.get("blobs") or []
        if not blobs:
            raise CostDetailsError("empty_manifest", "Azure reported a completed report with no files.", retryable=True)
        directory.mkdir(parents=True, exist_ok=True)
        paths: list[Path] = []
        for index, blob in enumerate(blobs):
            target = directory / f"{day.isoformat()}-{index}.csv"
            expected = int(blob.get("byteCount") or 0)
            link = _checked_url(str(blob.get("blobLink", "")), hosts=_blob_hosts())
            for attempt in range(1, 4):
                self.stats.calls += 1
                size = 0
                try:
                    async with self._http.stream("GET", link, timeout=httpx.Timeout(600, connect=30)) as response:
                        if response.status_code in {401, 403, 404}:
                            raise CostDetailsError("download_expired", "The report download link expired; the report will be requested again.", retryable=True)
                        if response.status_code >= 400:
                            raise httpx.TransportError("download failed")
                        with target.open("wb") as stream:
                            async for chunk in response.aiter_bytes(1 << 20):
                                size += len(chunk)
                                stream.write(chunk)
                except (httpx.TransportError, httpx.TimeoutException):
                    if attempt == 3:
                        raise CostDetailsError("download_failed", "The cost report could not be downloaded.", retryable=True) from None
                    await self._sleep(2.0 * attempt)
                    continue
                if expected and size != expected:
                    if attempt == 3:
                        raise CostDetailsError("download_incomplete", "The downloaded cost report is incomplete.", retryable=True)
                    await self._sleep(2.0 * attempt)
                    continue
                break
            paths.append(target)
        return paths

    async def daily_totals(self, subscription_id: str, start: date, end: date) -> dict[date, tuple[float, str]]:
        """Amortized cost per day from the Query API, used only to cross-check the downloaded reports."""
        totals: dict[date, tuple[float, str]] = {}
        cursor = start
        while cursor <= end:
            chunk_end = min(end, cursor + timedelta(days=179))
            totals.update(await self._query_range(subscription_id, cursor, chunk_end))
            cursor = chunk_end + timedelta(days=1)
        return totals

    async def _query_range(self, subscription_id: str, start: date, end: date) -> dict[date, tuple[float, str]]:
        url = f"{MANAGEMENT}/subscriptions/{subscription_id}/providers/Microsoft.CostManagement/query?api-version={COST_API_VERSION}"
        last_error: CostDetailsError | None = None
        for column in ("Cost", "PreTaxCost"):
            body = {
                "type": "AmortizedCost", "timeframe": "Custom",
                "timePeriod": {"from": f"{start.isoformat()}T00:00:00Z", "to": f"{end.isoformat()}T23:59:59Z"},
                "dataset": {"granularity": "Daily", "aggregation": {"total": {"name": column, "function": "Sum"}}},
            }
            response = await self._send("POST", url, json=body)
            try:
                self._raise_for(response, "the cost query")
            except CostDetailsError as error:
                if error.code in {"unauthorized", "forbidden"} or error.retryable:
                    raise
                last_error = error
                continue
            properties = response.json().get("properties", {})
            names = [item["name"].lower() for item in properties.get("columns", [])]
            result: dict[date, tuple[float, str]] = {}
            for row in properties.get("rows", []):
                values = dict(zip(names, row))
                stamp = str(values.get("usagedate", ""))
                if len(stamp) == 8 and stamp.isdigit():
                    result[date(int(stamp[:4]), int(stamp[4:6]), int(stamp[6:]))] = (
                        float(values.get("total", values.get(column.lower(), 0.0)) or 0.0), str(values.get("currency", "")))
            return result
        raise last_error or CostDetailsError("query_failed", "The cost query was rejected.")

    async def resource_count(self, subscription_id: str) -> int:
        response = await self._send(
            "POST", f"{MANAGEMENT}/providers/Microsoft.ResourceGraph/resources?api-version=2021-03-01",
            json={"subscriptions": [subscription_id], "query": "resources | summarize count()",
                  "options": {"resultFormat": "table"}},
        )
        self._raise_for(response, "the inventory probe")
        data = response.json().get("data", {})
        if isinstance(data, dict):
            rows = data.get("rows", [])
            return int(rows[0][0]) if rows else 0
        return int(next(iter(data[0].values()))) if data else 0

    async def subscription(self, subscription_id: str) -> dict:
        response = await self._send("GET", f"{MANAGEMENT}/subscriptions/{subscription_id}?api-version=2022-12-01")
        self._raise_for(response, "the subscription read")
        return response.json()
