from sens_mcp.formatter import format_price_response, format_tariffs_markdown

SAMPLE_PAYLOAD = {
    "meta": {
        "mode": "party_sheet",
        "date": "2026-08-21",
        "pricing_basis": "net_pln",
        "resolved": {"dso": "TAURON Dystrybucja S.A.", "tariff": "G12w"},
        "lastUpdatedAt": "2026-08-20T10:00:00Z",
        "pagination": {"page": 0, "size": 100, "has_more": False},
    },
    "catalog": {"parties": ["irrelevant", "verbose", "catalog", "data"]},
    "offers": [
        {
            "tariff_code": "G12w",
            "region": "Małopolskie",
            "variant": None,
            "zones": ["day", "night"],
            "supply": {"raw": "internal-blob", "source_value": 1.23, "source_unit": "pln/mwh"},
            "distribution": {"internal_id": "abc123"},
            "summary": {
                "total_avg_pln_per_kwh": 0.85,
                "energy_avg_pln_per_kwh": 0.55,
                "source_value": 999,
                "source_unit": "raw-unit",
            },
        }
    ],
    "unmatched": [],
    "warnings": [],
}


def test_summary_strips_audit_fields():
    result = format_price_response(SAMPLE_PAYLOAD, detail_level="summary")

    assert "catalog" not in result
    offer = result["offers"][0]
    assert offer["summary"]["total_avg_pln_per_kwh"] == 0.85
    assert "source_value" not in offer["summary"]
    assert "source_unit" not in offer["summary"]


def test_summary_keeps_core_meta_fields():
    result = format_price_response(SAMPLE_PAYLOAD, detail_level="summary")
    assert result["meta"]["mode"] == "party_sheet"
    assert result["meta"]["resolved"]["dso"] == "TAURON Dystrybucja S.A."


def test_detailed_returns_payload_unmodified():
    result = format_price_response(SAMPLE_PAYLOAD, detail_level="detailed")
    assert result is SAMPLE_PAYLOAD


def test_summary_always_emits_warnings_list():
    result = format_price_response(SAMPLE_PAYLOAD, detail_level="summary")
    assert result["warnings"] == []

    payload = dict(SAMPLE_PAYLOAD)
    payload["warnings"] = [{"code": "ambiguous_operator", "message": "did you mean: [...]"}]
    result = format_price_response(payload, detail_level="summary")
    assert result["warnings"] == payload["warnings"]

    payload = {k: v for k, v in SAMPLE_PAYLOAD.items() if k != "warnings"}
    result = format_price_response(payload, detail_level="summary")
    assert result["warnings"] == []


def test_format_tariffs_markdown_empty():
    assert "No tariffs" in format_tariffs_markdown([])


def test_format_tariffs_markdown_table():
    rows = [
        {"tariff_code": "G11", "operator_name": "TAURON", "tariff_type": "home", "zone_count": 1, "region": "Małopolskie"},
    ]
    md = format_tariffs_markdown(rows)
    assert "G11" in md
    assert "TAURON" in md
    assert md.startswith("| Code |")


def test_summary_keeps_customer_variant():
    """M36 (3.12): PROSUMER / NON_PROSUMER offers of one tariff must stay distinguishable in summary."""
    payload = {**SAMPLE_PAYLOAD, "offers": [{**SAMPLE_PAYLOAD["offers"][0], "customer_variant": "PROSUMER"}]}
    assert format_price_response(payload, detail_level="summary")["offers"][0]["customer_variant"] == "PROSUMER"


def test_summary_keeps_zone_schedule():
    # 18.12 ENERGY TREND: zone hours of a 3-zone tariff were only in detail_level="detailed"
    from sens_mcp.formatter import format_price_response
    zs = {"clock_basis": "WINTER_TIME", "windows": [{"zone_key": "MID_PRICE", "from": "22:00", "to": "06:00"}]}
    out = format_price_response({"offers": [{"tariff_code": "B23", "distribution": {"tariff_id": "x", "zone_schedule": zs}}]})
    assert out["offers"][0]["zone_schedule"] == zs


def test_summary_keeps_variant_select_and_totals():
    """F2-6/Q11 (21.12): Energa G12as 2027 -- the P3 fixed fee lives only in variants[]; summary must show it."""
    offer = {
        "tariff_code": "G12as", "variant": "wariant 3",
        "distribution": {"tariff_id": "energa-operator_g12as_v3_2027"},
        "summary": {"fixed_total_pln_per_month": 0},
        "variants": [{"select": {"PHASES": "P3"}, "summary": {
            "variable_total_pln_per_kwh": {"Dzienny": 0.38781}, "fixed_total_pln_per_month": 24.94,
            "fixed_total_note": None, "energy_avg_pln_per_kwh": None}}],
    }
    out = format_price_response({"offers": [offer]})["offers"][0]
    assert out["variant"] == "wariant 3"
    assert out["variants"] == [{"select": {"PHASES": "P3"},
                                "variable_total_pln_per_kwh": {"Dzienny": 0.38781}, "fixed_total_pln_per_month": 24.94}]
    assert "variants" not in format_price_response({"offers": [{**offer, "variants": None}]})["offers"][0]


def test_summary_keeps_status_and_expected_end():
    """F2-5 (QA 20.12): PAST_EXPECTED_END and expected_end were only in detailed."""
    offer = {"tariff_code": "G11", "distribution": {"tariff_id": "x_g11_2026", "status": "PAST_EXPECTED_END", "expected_end": "2026-12-31"},
             "summary": {}}
    out = format_price_response({"offers": [offer]})["offers"][0]
    assert out["status"] == "PAST_EXPECTED_END" and out["expected_end"] == "2026-12-31"


def test_summary_keeps_statutory_reliefs():
    relief = {"code": "MAX_PRICE_HOUSEHOLD_500", "kind": "MAIN", "variable_total_with_relief_pln_per_kwh": {"Całodobowy": 0.8905}}
    out = format_price_response({"offers": [{"tariff_code": "G11", "reliefs": [relief]}, {"tariff_code": "G12", "reliefs": None}]})
    assert out["offers"][0]["reliefs"] == [relief]
    assert "reliefs" not in out["offers"][1]
