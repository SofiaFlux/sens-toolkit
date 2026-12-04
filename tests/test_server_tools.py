import httpx
import pytest
import respx

from sens_mcp import server


@pytest.fixture(autouse=True)
def _fresh_client(monkeypatch):
    """Reset the module-level client and point it at a fixed base URL/key per test."""
    monkeypatch.setenv("SENS_API_KEY", "test-key-123")
    monkeypatch.setenv("SENS_BASE_URL", "https://api.getsens.energy")
    server._client = None
    yield
    server._client = None


@respx.mock
async def test_get_prices_success_summary_mode():
    route = respx.get("https://api.getsens.energy/api/v1/prices").mock(
        return_value=httpx.Response(
            200,
            json={
                "meta": {
                    "mode": "party_sheet",
                    "date": "2026-08-21",
                    "resolved": {"dso": "TAURON Dystrybucja S.A.", "tariff": "G12w"},
                    "lastUpdatedAt": "2026-08-20T10:00:00Z",
                },
                "offers": [
                    {
                        "tariff_code": "G12w",
                        "region": "Małopolskie",
                        "zones": ["day", "night"],
                        "summary": {
                            "total_avg_pln_per_kwh": 0.85,
                            "source_value": 999,
                        },
                    }
                ],
                "unmatched": [],
                "warnings": [],
            },
        )
    )
    respx.get("https://api.getsens.energy/api/v1/tariffs").mock(
        return_value=httpx.Response(200, json={"items": []})
    )

    result = await server.get_prices(dso="TAURON Dystrybucja S.A.", tariff="G12w")

    assert route.called
    assert result["status"] == "ok"
    assert result["offers"][0]["tariff_code"] == "G12w"
    assert "source_value" not in result["offers"][0]["summary"]

    request = route.calls.last.request
    assert request.headers["X-API-KEY"] == "test-key-123"
    assert route.calls.last.request.url.params["dso"] == "TAURON Dystrybucja S.A."
    assert route.calls.last.request.url.params["tariff"] == "G12w"


@respx.mock
async def test_get_prices_maps_401_to_structured_error():
    respx.get("https://api.getsens.energy/api/v1/tariffs").mock(
        return_value=httpx.Response(200, json={"items": []})
    )
    respx.get("https://api.getsens.energy/api/v1/prices").mock(
        return_value=httpx.Response(401, json={"error": "unauthorized"})
    )

    result = await server.get_prices(dso="TAURON Dystrybucja S.A.", tariff="G12w")

    assert result["status"] == "error"
    assert result["error_code"] == "UNAUTHORIZED"
    assert "remediation" in result


@respx.mock
async def test_get_prices_maps_500_to_structured_error():
    respx.get("https://api.getsens.energy/api/v1/tariffs").mock(
        return_value=httpx.Response(200, json={"items": []})
    )
    respx.get("https://api.getsens.energy/api/v1/prices").mock(
        return_value=httpx.Response(503, text="service unavailable")
    )

    result = await server.get_prices(dso="TAURON Dystrybucja S.A.", tariff="G12w")

    assert result["status"] == "error"
    assert result["error_code"] == "UPSTREAM_ERROR"


async def test_resolve_operator_tool_success():
    result = await server.resolve_operator(query="enea")
    assert result["dso"] == "Enea Operator Sp. z o.o."


@respx.mock
async def test_resolve_operator_tool_unresolvable_error_shape():
    respx.get("https://api.getsens.energy/api/v1/tariffs").mock(
        return_value=httpx.Response(200, json={"items": []})
    )

    result = await server.resolve_operator(query="xqzwv frobnicate qqqjjj")
    assert result["status"] == "error"
    assert result["error_code"] == "UNRESOLVABLE_OPERATOR"
    assert "major_dsos" in result["suggestions"] and len(result["suggestions"]["major_dsos"]) == 5


async def test_search_tariffs_tool_success():
    result = await server.search_tariffs(customer_type="home", zone_preference="1-zone")
    assert result["status"] == "ok"
    codes = {t["code"] for t in result["tariffs"]}
    assert codes == {"G11"}


async def test_search_tariffs_tool_bad_operator_error_shape():
    result = await server.search_tariffs(customer_type="home", operator="xqzwv frobnicate qqqjjj")
    assert result["status"] == "error"
    assert result["error_code"] == "UNRESOLVABLE_OPERATOR"
    assert "major_dsos" in result["suggestions"] and len(result["suggestions"]["major_dsos"]) == 5


async def test_search_tariffs_tool_ambiguous_operator_error_shape():
    result = await server.search_tariffs(customer_type="home", operator="ene")
    assert result["status"] == "error"
    assert result["error_code"] == "AMBIGUOUS_OPERATOR"
    assert "Enea Operator Sp. z o.o." in result["suggestions"]["did_you_mean"]
    assert "Energa-Operator S.A." in result["suggestions"]["did_you_mean"]


@respx.mock
async def test_search_tariffs_folds_in_live_catalog_metadata():
    """SENS-QA-20260910-023: the MCP tool should enrich its embedded fallback
    with codes that the live tariff catalog actually serves.
    """
    respx.get("https://api.getsens.energy/api/v1/tariffs").mock(
        return_value=httpx.Response(200, json={"data": [{"tariff_code": "G12as"}]})
    )

    result = await server.search_tariffs(customer_type="home")

    assert result["status"] == "ok"
    assert "G12as" in {row["code"] for row in result["tariffs"]}


def test_cheat_sheet_resource_mentions_tariff_groups():
    text = server.market_cheat_sheet()
    assert "G11" in text
    assert "TAURON Dystrybucja" in text


@respx.mock
async def test_get_prices_malformed_offer_shape_returns_structured_error():
    respx.get("https://api.getsens.energy/api/v1/tariffs").mock(
        return_value=httpx.Response(200, json={"items": []})
    )
    respx.get("https://api.getsens.energy/api/v1/prices").mock(
        return_value=httpx.Response(200, json={"meta": {}, "offers": ["not-a-dict"]})
    )

    result = await server.get_prices(dso="TAURON Dystrybucja S.A.", tariff="G12w")

    assert result["status"] == "error"
    assert result["error_code"] == "MALFORMED_RESPONSE"


@respx.mock
async def test_get_prices_response_never_leaks_legacy_polish_keys():
    """Regression lock for the dso/retailer/tariff rename: the MCP-facing
    response must never resurrect the legacy osd/sprzedawca/taryfa keys,
    even embedded inside meta.resolved.
    """
    respx.get("https://api.getsens.energy/api/v1/tariffs").mock(
        return_value=httpx.Response(200, json={"items": []})
    )
    respx.get("https://api.getsens.energy/api/v1/prices").mock(
        return_value=httpx.Response(
            200,
            json={
                "meta": {
                    "mode": "party_sheet",
                    "date": "2026-08-21",
                    "resolved": {"dso": "TAURON Dystrybucja S.A.", "tariff": "G12w"},
                    "lastUpdatedAt": "2026-08-20T10:00:00Z",
                },
                "offers": [
                    {
                        "tariff_code": "G12w",
                        "region": "Małopolskie",
                        "zones": ["day", "night"],
                        "summary": {"total_avg_pln_per_kwh": 0.85},
                    }
                ],
                "unmatched": [],
                "warnings": [],
            },
        )
    )

    result = await server.get_prices(dso="TAURON Dystrybucja S.A.", tariff="G12w")

    assert result["status"] == "ok"
    resolved = result["meta"]["resolved"]
    assert "osd" not in resolved
    assert "sprzedawca" not in resolved
    assert "taryfa" not in resolved
    assert resolved["dso"] == "TAURON Dystrybucja S.A."
    assert resolved["tariff"] == "G12w"


async def test_resolve_operator_response_never_leaks_legacy_polish_keys():
    """Regression lock: resolve_operator must return canonical `dso`, never
    the legacy `osd` key, for a known operator.
    """
    result = await server.resolve_operator(query="enea")
    assert "osd" not in result
    assert "dso" in result
    assert result["dso"] == "Enea Operator Sp. z o.o."


@respx.mock
async def test_get_regulated_fees_passes_the_range_and_returns_the_rates():
    route = respx.get("https://api.getsens.energy/api/v1/electricity/regulated-fees").mock(
        return_value=httpx.Response(200, json={
            "data": [{"type": "capacity", "customer_scope": "NON_LUMP_SUM", "amount": 0.1925, "unit": "PLN/kWh",
                      "valid_from": "2027-01-01", "valid_to": "2027-03-31",
                      "charging_window": {"from": "07:00", "to": "22:00", "days": "WORKDAYS"}}],
            "meta": {"from": "2027-01-01", "to": "2027-12-31", "count": 1}}))
    out = await server.get_regulated_fees(fee_type="capacity", customer_scope="NON_LUMP_SUM", date_from="2027-01-01", date_to="2027-12-31")
    assert out["status"] == "ok" and out["data"][0]["charging_window"]["from"] == "07:00"
    q = route.calls.last.request.url.params
    assert (q["type"], q["customer_scope"], q["from"], q["to"]) == ("capacity", "NON_LUMP_SUM", "2027-01-01", "2027-12-31") and "date" not in q


@respx.mock
async def test_get_regulatory_indicators_passes_filters():
    route = respx.get("https://api.getsens.energy/api/v1/electricity/regulatory-indicators").mock(
        return_value=httpx.Response(200, json={"data": [{"indicator": "average_market_price", "value": 486.14, "unit": "PLN/MWh",
                                                        "valid_from": "2026-01-01", "valid_to": "2026-03-31"}], "meta": {"count": 1}}))
    out = await server.get_regulatory_indicators(indicator="average_market_price", date_from="2026-01-01", date_to="2026-12-31")
    assert out["status"] == "ok" and out["data"][0]["value"] == 486.14
    q = route.calls.last.request.url.params
    assert (q["indicator"], q["from"], q["to"]) == ("average_market_price", "2026-01-01", "2026-12-31") and "tariff_group" not in q


@respx.mock
async def test_glossary_resource_serves_api_glossary():
    """13.11: sens://glossary is the API's /glossary.json, one source of truth for codes."""
    route = respx.get("https://api.getsens.energy/glossary.json").mock(
        return_value=httpx.Response(200, json={"variant_group": {"EM_UTILISATION": {"variants": {"SM_LE_0_1": "Sm <= 0.100"}}}})
    )
    text = await server.glossary()
    assert route.called
    assert "SM_LE_0_1" in text
