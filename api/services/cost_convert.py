"""Convert Azure Cost Details (amortized) CSV files into the FOCUS 1.2 shape the dashboard already reads.

The mapping follows Microsoft's published "Convert Cost Management data to FOCUS" guidance. Only the
amortized dataset is requested, so reservation and savings plan *purchases* are not in ``BilledCost``;
``EffectiveCost`` (the dashboard's financial basis) is complete.
"""

import csv
import gzip
import hashlib
import json
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path

FOCUS_COLUMNS = (
    "BilledCost", "BillingCurrency", "BillingPeriodEnd", "BillingPeriodStart", "ChargeCategory", "ChargeClass",
    "ChargePeriodEnd", "ChargePeriodStart", "CommitmentDiscountCategory", "CommitmentDiscountId",
    "CommitmentDiscountName", "CommitmentDiscountStatus", "CommitmentDiscountType", "ContractedCost",
    "ContractedUnitPrice", "EffectiveCost", "ListCost", "ListUnitPrice", "PricingCategory", "PricingCurrency",
    "PricingQuantity", "PricingUnit", "RegionId", "RegionName", "ResourceId", "ResourceName", "ResourceType",
    "ServiceCategory", "ServiceName", "SkuId", "SkuPriceId", "SubAccountId", "SubAccountName", "Tags",
    "x_EffectiveUnitPrice", "x_ResourceGroupName", "x_ResourceLocation", "x_ResourceType", "x_SkuMeterCategory",
    "x_SkuMeterId", "x_SkuMeterSubcategory", "x_SkuServiceFamily",
)

# Cost Details uses different header spellings for EA and MCA; each field lists its accepted names.
_ALIASES = {
    "date": ("date",),
    "subscription": ("subscriptionid",),
    "subscription_name": ("subscriptionname",),
    "cost": ("costinbillingcurrency", "cost"),
    "billing_currency": ("billingcurrency", "billingcurrencycode"),
    "pricing_currency": ("pricingcurrency", "pricingcurrencycode"),
    "payg_cost": ("paygcostinbillingcurrency",),
    "payg_price": ("paygprice",),
    "unit_price": ("unitprice",),
    "effective_price": ("effectiveprice",),
    "exchange_rate": ("exchangeratepricingtobilling",),
    "quantity": ("quantity",),
    "unit": ("unitofmeasure",),
    "resource_id": ("resourceid",),
    "resource_name": ("resourcename",),
    "resource_group": ("resourcegroupname", "resourcegroup"),
    "location": ("resourcelocation",),
    "location_name": ("location", "meterregion"),
    "meter_id": ("meterid",),
    "meter_name": ("metername",),
    "meter_category": ("metercategory",),
    "meter_subcategory": ("metersubcategory",),
    "product_id": ("productid",),
    "service_family": ("servicefamily",),
    "consumed_service": ("consumedservice",),
    "charge_type": ("chargetype",),
    "pricing_model": ("pricingmodel",),
    "benefit_id": ("benefitid", "reservationid"),
    "benefit_name": ("benefitname", "reservationname"),
    "tags": ("tags",),
    "period_start": ("billingperiodstartdate",),
    "period_end": ("billingperiodenddate",),
}
_REQUIRED = ("date", "subscription", "cost", "billing_currency")
_MULTIPLIERS = {"": 1, "k": 1_000, "m": 1_000_000, "b": 1_000_000_000}
_BLOCK = re.compile(r"^\s*(\d[\d,]*(?:\.\d+)?)\s*([KkMmBb]?)\s*(?:/\s*|\s+)?(.*)$")


class CostDetailsFormatError(RuntimeError):
    """The downloaded report is not a usable Cost Details file; retrying will not change it."""


@dataclass(frozen=True)
class ConvertedDay:
    path: Path
    rows: int
    effective_cost: Decimal
    billed_cost: Decimal
    list_cost: Decimal
    currency: str
    size: int
    sha256: str


def _money(value: Decimal) -> str:
    text = format(value, "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def _decimal(value: str | None, column: str) -> Decimal:
    try:
        number = Decimal((value or "").strip() or "0")
    except InvalidOperation:
        raise CostDetailsFormatError(f"Cost Details column {column} contains a non-numeric value.") from None
    if not number.is_finite():
        raise CostDetailsFormatError(f"Cost Details column {column} contains a non-finite value.")
    return number


def charge_day(value: str) -> date:
    """Cost Details writes MM/DD/YYYY for most agreements and ISO dates for others."""
    text = (value or "").strip()
    for pattern in ("%m/%d/%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(text[:10], pattern).date()
        except ValueError:
            continue
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).date()
    except ValueError:
        raise CostDetailsFormatError("A Cost Details row has an unrecognized date.") from None


def pricing_block(unit: str) -> tuple[Decimal, str]:
    """Split a unit of measure such as '10K', '1/Hour' or '100 Hours' into its block size and unit."""
    match = _BLOCK.match(unit or "")
    if not match:
        return Decimal(1), (unit or "").strip()
    size = Decimal(match.group(1).replace(",", "")) * _MULTIPLIERS[match.group(2).lower()]
    return (size if size > 0 else Decimal(1)), match.group(3).strip()


def arm_resource_type(resource_id: str) -> str:
    """Microsoft.Sql/servers/databases for /providers/Microsoft.Sql/servers/s/databases/d."""
    parts = [part for part in resource_id.split("/") if part]
    lowered = [part.lower() for part in parts]
    if "providers" not in lowered:
        return ""
    rest = parts[len(lowered) - 1 - lowered[::-1].index("providers") + 1:]
    if len(rest) < 3:
        return ""
    return "/".join([rest[0], *rest[1::2]])


def normalize_tags(value: str | None) -> str:
    text = (value or "").strip()
    if not text:
        return ""
    for candidate in (text, "{" + text + "}"):
        try:
            parsed = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict):
            return json.dumps({str(k): str(v) for k, v in parsed.items()}, separators=(",", ":"), ensure_ascii=False)
    return ""


def _lookup(fieldnames: Iterable[str]) -> dict[str, str | None]:
    lowered = {name.strip().lower(): name for name in fieldnames if name}
    return {key: next((lowered[alias] for alias in names if alias in lowered), None) for key, names in _ALIASES.items()}


def _iso(day: date) -> str:
    return f"{day.isoformat()}T00:00:00Z"


def _rows(files: list[Path]):
    for path in files:
        with path.open("rb") as raw:
            gzipped = raw.read(2) == b"\x1f\x8b"
        opener = gzip.open if gzipped else open
        try:
            with opener(path, "rt", encoding="utf-8-sig", newline="") as stream:
                reader = csv.DictReader(stream)
                mapping = _lookup(reader.fieldnames or [])
                missing = [key for key in _REQUIRED if mapping[key] is None]
                if missing:
                    raise CostDetailsFormatError(
                        "The Cost Details file is missing required columns: " + ", ".join(sorted(missing)) + ".")
                for row in reader:
                    yield mapping, row
        except (gzip.BadGzipFile, EOFError, UnicodeDecodeError, csv.Error) as error:
            raise CostDetailsFormatError("The Cost Details file is not valid CSV.") from error


def convert_range(
    sources: list[Path], path_for: Callable[[date], Path], *, start: date, end: date, subscription_id: str,
) -> dict[date, ConvertedDay]:
    """Stream a Cost Details report covering ``start``..``end`` into one gzip FOCUS CSV per day it contains."""
    totals: dict[date, list] = {}
    sinks: dict[date, tuple] = {}
    try:
        for mapping, row in _rows(sources):
            def field(key: str) -> str:
                column = mapping[key]
                return (row.get(column) or "").strip() if column else ""

            day = charge_day(field("date"))
            if not start <= day <= end:
                raise CostDetailsFormatError("Cost Details returned charges outside the requested days.")
            if day not in sinks:
                stream = gzip.open(path_for(day), "wt", encoding="utf-8", newline="", compresslevel=6)
                sink = csv.DictWriter(stream, fieldnames=FOCUS_COLUMNS, lineterminator="\n")
                sink.writeheader()
                sinks[day] = (stream, sink)
                totals[day] = [0, Decimal(0), Decimal(0), Decimal(0), set()]
            writer = sinks[day][1]
            next_day = day + timedelta(days=1)
            if field("subscription").lower() != subscription_id:
                raise CostDetailsFormatError("Cost Details returned a subscription other than the configured target.")
            currency = field("billing_currency")
            if not currency:
                raise CostDetailsFormatError("A Cost Details row has no billing currency.")
            totals[day][4].add(currency)
            cost = _decimal(field("cost"), "cost")
            charge_type = field("charge_type").lower()
            model = re.sub(r"[^a-z]", "", field("pricing_model").lower())
            committed = model in {"reservation", "savingsplan"}
            unused = charge_type in {"unusedreservation", "unusedsavingsplan"}
            billed = Decimal(0) if committed and not unused and charge_type in {"", "usage"} else cost
            exchange = _decimal(field("exchange_rate"), "exchangeRatePricingToBilling") or Decimal(1)
            block, unit = pricing_block(field("unit"))
            quantity = _decimal(field("quantity"), "quantity")
            payg_price = _decimal(field("payg_price"), "PayGPrice") * exchange
            unit_price = _decimal(field("unit_price"), "unitPrice") * exchange
            if mapping["payg_cost"] and field("payg_cost"):
                list_cost = _decimal(field("payg_cost"), "paygCostInBillingCurrency")
            else:
                list_cost = payg_price * quantity / block
            resource_id = field("resource_id")
            location = field("location").lower().replace(" ", "")
            group = field("resource_group")
            period_start = charge_day(field("period_start")) if field("period_start") else day.replace(day=1)
            period_end = (charge_day(field("period_end")) + timedelta(days=1)) if field("period_end") else (
                (day.replace(day=28) + timedelta(days=4)).replace(day=1))
            if charge_type == "refund":
                category, charge_class = "Usage", "Correction"
            elif charge_type == "roundingadjustment":
                category, charge_class = "Adjustment", ""
            elif charge_type in {"purchase", "tax", "credit"}:
                category, charge_class = charge_type.capitalize(), ""
            else:
                category, charge_class = "Usage", ""
            kind = "Savings Plan" if model == "savingsplan" else "Reservation" if model == "reservation" else ""
            family = field("service_family") or "Other"
            meter_category = field("meter_category") or field("consumed_service") or "Other"
            writer.writerow({
                "BilledCost": _money(billed), "BillingCurrency": currency,
                "BillingPeriodEnd": _iso(period_end), "BillingPeriodStart": _iso(period_start),
                "ChargeCategory": category, "ChargeClass": charge_class,
                "ChargePeriodEnd": _iso(next_day), "ChargePeriodStart": _iso(day),
                "CommitmentDiscountCategory": "Spend" if model == "savingsplan" else "Usage" if kind else "",
                "CommitmentDiscountId": field("benefit_id") if kind else "",
                "CommitmentDiscountName": field("benefit_name") if kind else "",
                "CommitmentDiscountStatus": "Unused" if unused else "Used" if kind else "",
                "CommitmentDiscountType": kind,
                "ContractedCost": _money(unit_price * quantity / block),
                "ContractedUnitPrice": _money(unit_price), "EffectiveCost": _money(cost),
                "ListCost": _money(list_cost), "ListUnitPrice": _money(payg_price),
                "PricingCategory": {"ondemand": "Standard", "spot": "Dynamic"}.get(model, "Committed" if kind else ""),
                "PricingCurrency": field("pricing_currency") or currency,
                "PricingQuantity": _money(quantity / block), "PricingUnit": unit,
                "RegionId": location, "RegionName": field("location_name") or field("location"),
                "ResourceId": resource_id,
                "ResourceName": field("resource_name") or (resource_id.rstrip("/").rsplit("/", 1)[-1] if resource_id else ""),
                "ResourceType": arm_resource_type(resource_id), "ServiceCategory": family, "ServiceName": meter_category,
                "SkuId": field("product_id") or field("meter_id"), "SkuPriceId": field("meter_id"),
                "SubAccountId": subscription_id, "SubAccountName": field("subscription_name") or subscription_id,
                "Tags": normalize_tags(field("tags")),
                "x_EffectiveUnitPrice": _money(_decimal(field("effective_price"), "effectivePrice") * exchange),
                "x_ResourceGroupName": group, "x_ResourceLocation": field("location"),
                "x_ResourceType": arm_resource_type(resource_id), "x_SkuMeterCategory": meter_category,
                "x_SkuMeterId": field("meter_id"), "x_SkuMeterSubcategory": field("meter_subcategory"),
                "x_SkuServiceFamily": family,
            })
            record = totals[day]
            record[0] += 1
            record[1] += cost
            record[2] += billed
            record[3] += list_cost
    finally:
        for stream, _ in sinks.values():
            stream.close()
    converted: dict[date, ConvertedDay] = {}
    for day, (count, effective, billed_sum, listed, currencies) in totals.items():
        if len(currencies) > 1:
            raise CostDetailsFormatError("Cost Details returned more than one billing currency for the day.")
        path = path_for(day)
        digest = hashlib.sha256()
        with path.open("rb") as stream:
            for block_bytes in iter(lambda: stream.read(1 << 20), b""):
                digest.update(block_bytes)
        converted[day] = ConvertedDay(path, count, effective, billed_sum, listed, next(iter(currencies), ""),
                                      path.stat().st_size, digest.hexdigest())
    return converted


def convert_day(sources: list[Path], destination: Path, *, day: date, subscription_id: str) -> ConvertedDay:
    """One-day convenience wrapper over ``convert_range``."""
    converted = convert_range(sources, lambda _: destination, start=day, end=day, subscription_id=subscription_id)
    if day in converted:
        return converted[day]
    with gzip.open(destination, "wt", encoding="utf-8", newline="") as stream:
        csv.DictWriter(stream, fieldnames=FOCUS_COLUMNS, lineterminator="\n").writeheader()
    return ConvertedDay(destination, 0, Decimal(0), Decimal(0), Decimal(0), "", destination.stat().st_size,
                        hashlib.sha256(destination.read_bytes()).hexdigest())
