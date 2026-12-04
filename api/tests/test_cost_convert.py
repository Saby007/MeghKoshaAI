import csv
import gzip
from datetime import date
from decimal import Decimal

import pytest

from services import cost_convert, focus_cost_reader, manual_focus
from cost_details_fixture import HEADER, SUB, csv_bytes, day_rows, day_total

DAY = date(2026, 3, 5)


def convert(tmp_path, rows, *, day=DAY, header=None):
    source = tmp_path / "source.csv"
    if header is None:
        source.write_bytes(csv_bytes(rows))
    else:
        with source.open("w", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=header, lineterminator="\n")
            writer.writeheader()
            writer.writerows(rows)
    return cost_convert.convert_day([source], tmp_path / "out.csv.gz", day=day, subscription_id=SUB)


def focus_rows(result):
    with gzip.open(result.path, "rt", encoding="utf-8", newline="") as stream:
        return list(csv.DictReader(stream))


def test_converted_file_is_accepted_by_the_existing_parser_and_totals_match(tmp_path):
    result = convert(tmp_path, day_rows(DAY))
    assert result.rows == 2 and float(result.effective_cost) == pytest.approx(day_total())
    data = focus_cost_reader.build_focus_cost_data(
        {"d": result.path}, [SUB], period_bounds=(str(DAY), str(DAY)), account_input=False)
    assert data.currency == "USD" and data.row_count == 2
    assert sum(data.effective_cost_by_subscription.values()) == pytest.approx(day_total())
    evidence = manual_focus.parse_files({"d.csv.gz": result.path}, SUB, "2026-03-06T00:00:00Z")
    assert evidence.coverage["startDate"] == evidence.coverage["endDate"] == "2026-03-05"


def test_field_mapping_follows_the_microsoft_focus_conversion(tmp_path):
    vm, storage = focus_rows(convert(tmp_path, day_rows(DAY)))
    assert vm["ChargePeriodStart"] == "2026-03-05T00:00:00Z" and vm["ChargePeriodEnd"] == "2026-03-06T00:00:00Z"
    assert vm["BillingPeriodStart"] == "2026-03-01T00:00:00Z" and vm["BillingPeriodEnd"] == "2026-04-01T00:00:00Z"
    assert vm["ServiceName"] == "Virtual Machines" and vm["ServiceCategory"] == "Compute"
    assert vm["ResourceType"] == vm["x_ResourceType"] == "Microsoft.Compute/virtualMachines"
    assert vm["ResourceName"] == "vm1" and vm["x_ResourceGroupName"] == "rg-app" and vm["RegionId"] == "centralindia"
    assert vm["PricingCategory"] == "Standard" and vm["PricingUnit"] == "Hour" and Decimal(vm["PricingQuantity"]) == 24
    assert Decimal(vm["ListCost"]) == Decimal("6") and Decimal(vm["ContractedCost"]) == Decimal("4.8")
    assert Decimal(vm["EffectiveCost"]) == Decimal(vm["BilledCost"]) == Decimal("4.8")
    assert focus_cost_reader._tags(vm["Tags"]) == {"application": "Shop", "team": "Core"}
    assert storage["Tags"] == "" and storage["ResourceType"] == "Microsoft.Storage/storageAccounts"


def test_pricing_block_sizes_and_resource_types():
    assert cost_convert.pricing_block("10K") == (Decimal(10000), "")
    assert cost_convert.pricing_block("1/Hour") == (Decimal(1), "Hour")
    assert cost_convert.pricing_block("100 Hours") == (Decimal(100), "Hours")
    assert cost_convert.pricing_block("1 GiB Second") == (Decimal(1), "GiB Second")
    assert cost_convert.pricing_block("Hour") == (Decimal(1), "Hour")
    assert cost_convert.arm_resource_type(
        "/subscriptions/x/resourceGroups/rg/providers/Microsoft.Sql/servers/s/databases/d") == "Microsoft.Sql/servers/databases"
    assert cost_convert.arm_resource_type("/subscriptions/x/resourceGroups/rg") == ""


@pytest.mark.parametrize("text, expected", [('{"a":"b"}', '{"a":"b"}'), ('"a": "b", "c": "d"', '{"a":"b","c":"d"}'), ("garbage", ""), ("", "")])
def test_tags_are_normalized_from_both_cost_details_spellings(text, expected):
    assert cost_convert.normalize_tags(text) == expected


def test_commitment_rows_keep_effective_cost_and_zero_the_billed_cost(tmp_path):
    reserved, unused, plain = [dict(row) for row in day_rows(DAY)] + [dict(day_rows(DAY)[0])]
    reserved.update({"pricingModel": "Reservation", "benefitId": "ri-1", "benefitName": "ri-vm", "costInBillingCurrency": "3"})
    unused.update({"pricingModel": "Reservation", "chargeType": "UnusedReservation", "ResourceId": "", "costInBillingCurrency": "1.5"})
    plain.update({"pricingModel": "SavingsPlan", "benefitId": "sp-1", "costInBillingCurrency": "2"})
    first, second, third = focus_rows(convert(tmp_path, [reserved, unused, plain]))
    assert (first["EffectiveCost"], first["BilledCost"]) == ("3", "0")
    assert first["CommitmentDiscountType"] == "Reservation" and first["CommitmentDiscountStatus"] == "Used"
    assert first["PricingCategory"] == "Committed" and first["CommitmentDiscountId"] == "ri-1"
    assert (second["EffectiveCost"], second["BilledCost"], second["CommitmentDiscountStatus"]) == ("1.5", "1.5", "Unused")
    assert third["CommitmentDiscountType"] == "Savings Plan" and third["CommitmentDiscountCategory"] == "Spend"


def test_enterprise_agreement_headers_and_iso_dates_are_accepted(tmp_path):
    rename = {"billingCurrency": "BillingCurrencyCode", "costInBillingCurrency": "CostInBillingCurrency"}
    header = [rename.get(name, name) for name in HEADER]
    rows = []
    for row in day_rows(DAY):
        row = {rename.get(key, key): value for key, value in row.items()}
        row["date"] = DAY.isoformat()
        row["paygCostInBillingCurrency"] = ""
        rows.append(row)
    result = convert(tmp_path, rows, header=header)
    assert result.rows == 2 and result.currency == "USD"
    assert Decimal(focus_rows(result)[0]["ListCost"]) == Decimal("6")  # PayGPrice 0.25 x 24


@pytest.mark.parametrize("mutation, message", [
    (lambda row: row.update({"date": "03/06/2026"}), "outside the requested day"),
    (lambda row: row.update({"SubscriptionId": "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"}), "other than the configured target"),
    (lambda row: row.update({"costInBillingCurrency": "abc"}), "non-numeric"),
    (lambda row: row.update({"billingCurrency": ""}), "no billing currency"),
    (lambda row: row.update({"date": "nonsense"}), "unrecognized date"),
])
def test_unusable_rows_fail_loudly_instead_of_corrupting_totals(tmp_path, mutation, message):
    rows = day_rows(DAY)
    mutation(rows[0])
    with pytest.raises(cost_convert.CostDetailsFormatError, match=message):
        convert(tmp_path, rows)


def test_missing_required_columns_are_reported(tmp_path):
    header = [name for name in HEADER if name != "costInBillingCurrency"]
    rows = [{key: value for key, value in row.items() if key in header} for row in day_rows(DAY)]
    with pytest.raises(cost_convert.CostDetailsFormatError, match="missing required columns: cost"):
        convert(tmp_path, rows, header=header)


def test_multiple_report_partitions_are_merged_and_gzip_sources_are_read(tmp_path):
    first, second = tmp_path / "a.csv", tmp_path / "b.csv.gz"
    first.write_bytes(csv_bytes(day_rows(DAY)[:1]))
    second.write_bytes(gzip.compress(csv_bytes(day_rows(DAY)[1:])))
    result = cost_convert.convert_day([first, second], tmp_path / "out.csv.gz", day=DAY, subscription_id=SUB)
    assert result.rows == 2 and float(result.effective_cost) == pytest.approx(day_total())


def test_a_multi_day_report_is_split_into_one_file_per_day_even_when_rows_are_interleaved(tmp_path):
    days = [date(2026, 3, 5), date(2026, 3, 6), date(2026, 3, 7)]
    rows = [row for position in range(2) for day in days for row in [day_rows(day)[position]]]  # day order is not guaranteed
    source = tmp_path / "range.csv"
    source.write_bytes(csv_bytes(rows))
    result = cost_convert.convert_range([source], lambda day: tmp_path / f"{day}.csv.gz", start=days[0], end=days[-1], subscription_id=SUB)
    assert sorted(result) == days
    for day in days:
        assert result[day].rows == 2 and float(result[day].effective_cost) == pytest.approx(day_total())
        with gzip.open(result[day].path, "rt", encoding="utf-8") as stream:
            assert {row["ChargePeriodStart"] for row in csv.DictReader(stream)} == {f"{day.isoformat()}T00:00:00Z"}


def test_days_without_charges_are_absent_from_a_range_result(tmp_path):
    source = tmp_path / "range.csv"
    source.write_bytes(csv_bytes(day_rows(date(2026, 3, 5))))
    result = cost_convert.convert_range([source], lambda day: tmp_path / f"{day}.csv.gz", start=date(2026, 3, 5), end=date(2026, 3, 7), subscription_id=SUB)
    assert list(result) == [date(2026, 3, 5)]
