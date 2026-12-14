"""M55 (QA Nexa 14.12): annual_kwh had no visible effect in summary mode; the resolved capacity-fee band was dropped."""
from sens_mcp.formatter import format_price_response


def _payload(national_fees):
    return {"meta": {}, "offers": [{"tariff_code": "G11", "summary": {"fixed_total_pln_per_month": 11.46},
                                    "global": {"national_fees": national_fees}}]}


def test_resolved_household_band_is_kept_apart_from_fixed_total():
    out = format_price_response(_payload({"capacity_fee_household": {"resolved": {"band": "1200–2800 kWh", "value_pln_per_month": 17.18}}}))
    offer = out["offers"][0]
    assert offer["capacity_fee"] == {"household_pln_per_month": 17.18, "household_band": "1200–2800 kWh", "in_fixed_total": False}
    assert offer["summary"]["fixed_total_pln_per_month"] == 11.46


def test_without_annual_kwh_the_band_is_unknown():
    out = format_price_response(_payload({"capacity_fee_household": {"bands": [{"label": "a"}]}}))
    fee = out["offers"][0]["capacity_fee"]
    assert fee["household_pln_per_month"] is None and "annual_kwh" in fee["household_note"]


def test_non_household_rate_per_kwh():
    out = format_price_response(_payload({"capacity_fee_non_household_pln_per_kwh": 0.2194}))
    assert out["offers"][0]["capacity_fee"]["non_household_pln_per_kwh"] == 0.2194


def test_no_national_fees_no_field():
    assert "capacity_fee" not in format_price_response(_payload(None))["offers"][0]
