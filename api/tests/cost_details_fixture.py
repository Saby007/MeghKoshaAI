"""A simulated Azure Cost Management endpoint for tests: reports, polling, downloads and the Query API."""

import csv
import io
import json
from datetime import date, timedelta

import httpx

SUB = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
HEADER = (
    "invoiceId,billingAccountId,billingPeriodEndDate,billingPeriodStartDate,date,serviceFamily,meterId,meterName,"
    "meterCategory,meterSubCategory,ProductId,SubscriptionId,subscriptionName,resourceGroupName,ResourceId,"
    "resourceLocation,location,effectivePrice,quantity,unitOfMeasure,chargeType,billingCurrency,pricingCurrency,"
    "costInBillingCurrency,paygCostInBillingCurrency,exchangeRatePricingToBilling,tags,PayGPrice,term,pricingModel,"
    "unitPrice,benefitId,benefitName"
).split(",")


def day_rows(day: date, *, scale: float = 1.0) -> list[dict]:
    """Two resources per day; one VM with tags and one storage account without."""
    stamp = day.strftime("%m/%d/%Y")
    base = {name: "" for name in HEADER}
    base.update({
        "date": stamp, "SubscriptionId": SUB, "subscriptionName": "Synthetic subscription", "billingCurrency": "USD",
        "pricingCurrency": "USD", "exchangeRatePricingToBilling": "1", "chargeType": "Usage", "pricingModel": "OnDemand",
        "resourceLocation": "centralindia", "location": "IN Central", "resourceGroupName": "rg-app",
    })
    vm = {**base, "serviceFamily": "Compute", "meterCategory": "Virtual Machines", "meterSubCategory": "Dsv5 Series",
          "meterId": "meter-vm", "meterName": "D4s v5", "ProductId": "DZH-VM", "unitOfMeasure": "1 Hour", "quantity": "24",
          "unitPrice": "0.2", "effectivePrice": "0.2", "PayGPrice": "0.25", "paygCostInBillingCurrency": str(round(6 * scale, 4)),
          "costInBillingCurrency": str(round(4.8 * scale, 4)), "tags": '{"Application":"Shop","Team":"Core"}',
          "ResourceId": f"/subscriptions/{SUB}/resourceGroups/rg-app/providers/Microsoft.Compute/virtualMachines/vm1"}
    storage = {**base, "serviceFamily": "Storage", "meterCategory": "Storage", "meterSubCategory": "Hot LRS",
               "meterId": "meter-st", "meterName": "Hot Data Stored", "ProductId": "DZH-ST", "unitOfMeasure": "10K",
               "quantity": "20000", "unitPrice": "0.05", "effectivePrice": "0.05", "PayGPrice": "0.05",
               "paygCostInBillingCurrency": str(round(0.1 * scale, 4)), "costInBillingCurrency": str(round(0.1 * scale, 4)),
               "ResourceId": f"/subscriptions/{SUB}/resourceGroups/rg-app/providers/Microsoft.Storage/storageAccounts/st1"}
    return [vm, storage]


def day_total(scale: float = 1.0) -> float:
    return round(4.8 * scale, 4) + round(0.1 * scale, 4)


def csv_bytes(rows: list[dict]) -> bytes:
    stream = io.StringIO()
    writer = csv.DictWriter(stream, fieldnames=HEADER, lineterminator="\n")
    writer.writeheader()
    writer.writerows(rows)
    return stream.getvalue().encode()


class FakeAzure:
    """Routes the calls the sync makes; knobs let tests inject throttling, failures and denials."""

    def __init__(self):
        self.report_requests: dict[date, int] = {}
        self.range_requests: list[tuple[date, date]] = []
        self.fail_days: set[date] = set()
        self.empty_days: set[date] = set()
        self.throttle_first: set[date] = set()
        self.forbid_query = False
        self.forbid_reports = False
        self.query_scale = 1.0
        self.scales: dict[date, float] = {}
        self.sleeps: list[float] = []
        self.polls = 0

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(self.handle))

    @staticmethod
    def _days(first: date, last: date) -> list[date]:
        return [first + timedelta(days=offset) for offset in range((last - first).days + 1)]

    def _range_csv(self, first: date, last: date) -> bytes:
        rows = []
        for day in reversed(self._days(first, last)):  # newest first, like an unordered export
            if day not in self.empty_days:
                rows.extend(day_rows(day, scale=self.scales.get(day, 1.0)))
        return csv_bytes(rows)

    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/generateCostDetailsReport"):
            if self.forbid_reports:
                return httpx.Response(403, json={"error": {"code": "AuthorizationFailed", "message": "no cost access"}})
            body = json.loads(request.content)
            first, last = date.fromisoformat(body["timePeriod"]["start"]), date.fromisoformat(body["timePeriod"]["end"])
            self.report_requests[first] = self.report_requests.get(first, 0) + 1
            self.range_requests.append((first, last))
            if first in self.throttle_first:
                self.throttle_first.discard(first)
                return httpx.Response(429, headers={"Retry-After": "7"})
            location = f"https://management.azure.com/subscriptions/{SUB}/providers/Microsoft.CostManagement/costDetailsOperationResults/{first}_{last}?api-version=2025-03-01&sig=secret"
            return httpx.Response(202, headers={"Location": location, "Retry-After": "20"})
        if "/costDetailsOperationResults/" in path:
            self.polls += 1
            first, last = (date.fromisoformat(part) for part in path.rsplit("/", 1)[1].split("_"))
            span = self._days(first, last)
            if any(day in self.fail_days for day in span):
                return httpx.Response(200, json={"status": "Failed"})
            if all(day in self.empty_days for day in span):
                return httpx.Response(200, json={"status": "NoDataFound"})
            size = len(self._range_csv(first, last))
            return httpx.Response(200, json={"status": "Completed", "manifest": {"blobCount": 1, "byteCount": size, "blobs": [{
                "blobLink": f"https://ccmreportstorageeastus2.blob.core.windows.net/reports/{first}_{last}.csv?sig=secret", "byteCount": size}]}})
        if request.url.host.endswith(".blob.core.windows.net"):
            first, last = (date.fromisoformat(part) for part in path.rsplit("/", 1)[1].removesuffix(".csv").split("_"))
            return httpx.Response(200, content=self._range_csv(first, last))
        if path.endswith("/providers/Microsoft.CostManagement/query"):
            if self.forbid_query:
                return httpx.Response(403, json={"error": {"code": "AuthorizationFailed", "message": "no query access"}})
            period = json.loads(request.content)["timePeriod"]
            start, end = date.fromisoformat(period["from"][:10]), date.fromisoformat(period["to"][:10])
            rows, cursor = [], start
            while cursor <= end:
                rows.append([day_total(self.query_scale * self.scales.get(cursor, 1.0)), int(cursor.strftime("%Y%m%d")), "USD"])
                cursor += timedelta(days=1)
            return httpx.Response(200, json={"properties": {"columns": [
                {"name": "Cost"}, {"name": "UsageDate"}, {"name": "Currency"}], "rows": rows}})
        if path.endswith("/providers/Microsoft.ResourceGraph/resources"):
            if json.loads(request.content).get("options", {}).get("resultFormat") == "table":
                return httpx.Response(200, json={"data": {"columns": [{"name": "count_"}], "rows": [[1234]]}})
            return httpx.Response(200, json={"data": [{"count_": 1234}]})  # Azure's default objectArray shape
        if path.startswith("/subscriptions/") and request.method == "GET":
            return httpx.Response(200, json={"subscriptionId": SUB, "displayName": "Synthetic subscription"})
        return httpx.Response(404, json={"error": {"code": "NotFound", "message": path}})
