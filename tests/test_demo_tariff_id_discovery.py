"""Demo 30.11: Sonnet/Haiku could not get from 'TAURON B21' to tariff_id 'tauron-dystrybucja_b21_2026'."""

import httpx
import pytest
import respx

from sens_mcp import server

BASE = "https://api.getsens.energy"


@pytest.fixture(autouse=True)
def _fresh_client(monkeypatch):
    monkeypatch.setenv("SENS_API_KEY", "test-key-123")
    monkeypatch.setenv("SENS_BASE_URL", BASE)
    server._client = None
    yield
    server._client = None


def _offer(tid, variant=None):
    return {
        "tariff_code": "B21",
        "variant": variant,
        "zones": ["Całodobowy"],
        "summary": {"power_total_pln_per_kw_month": 18.71},
        "distribution": {
            "source": "tariff",
            "operator": "Tauron Dystrybucja S.A.",
            "tariff_id": tid,
            "effective_from": "2026-01-01",
            "effective_to": "2026-12-31",
        },
    }


def _prices(*offers):
    return httpx.Response(200, json={"meta": {"mode": "party_sheet"}, "offers": list(offers), "warnings": []})


@respx.mock
async def test_bare_code_as_tariff_id_tells_the_model_how_to_call():
    components = respx.get(f"{BASE}/api/v1/tariffs/components")
    result = await server.get_tariff_components("B21")
    assert not components.called
    assert result["error_code"] == "NOT_FOUND"
    assert "dso=" in result["remediation"] and "tariff='B21'" in result["remediation"]


@respx.mock
async def test_dso_and_code_resolve_to_the_served_tariff_id():
    respx.get(f"{BASE}/api/v1/prices").mock(return_value=_prices(_offer("tauron-dystrybucja_b21_2026")))
    components = respx.get(f"{BASE}/api/v1/tariffs/components").mock(
        return_value=httpx.Response(200, json={"data": [{"tariff_id": "tauron-dystrybucja_b21_2026", "name": "x", "value": 1}]})
    )
    result = await server.get_tariff_components(dso="TAURON Dystrybucja", tariff="B21")
    assert result["status"] == "ok"
    assert result["resolved_tariff_id"] == "tauron-dystrybucja_b21_2026"
    assert components.calls.last.request.url.params["tariff_id"] == "tauron-dystrybucja_b21_2026"


@respx.mock
async def test_two_served_variants_are_ambiguous_not_guessed():
    respx.get(f"{BASE}/api/v1/prices").mock(return_value=_prices(_offer("x_b21_v1_2026", "v1"), _offer("x_b21_v2_2026", "v2")))
    components = respx.get(f"{BASE}/api/v1/tariffs/components")
    result = await server.get_tariff_components(dso="X", tariff="B21")
    assert not components.called
    assert result["error_code"] == "AMBIGUOUS_TARIFF"
    assert [c["tariff_id"] for c in result["suggestions"]["candidates"]] == ["x_b21_v1_2026", "x_b21_v2_2026"]


@respx.mock
async def test_get_prices_summary_keeps_the_tariff_id():
    respx.get(f"{BASE}/api/v1/prices").mock(return_value=_prices(_offer("tauron-dystrybucja_b21_2026")))
    result = await server.get_prices(dso="TAURON Dystrybucja", tariff="B21")
    assert result["offers"][0]["distribution_tariff_id"] == "tauron-dystrybucja_b21_2026"


NOTICE = (
    "Informacja pozyskana ze strony internetowej bip.ure.gov.pl (decyzja Prezesa URE nr "
    "DRE.WRE.4211.54.8.2025.ASa1 z dnia 2025-12-17 zatwierdzająca taryfę), wg stanu strony"
)


def _prices_with(attribution, *offers):
    return httpx.Response(
        200, json={"meta": {"mode": "party_sheet", "attribution": attribution}, "offers": list(offers), "warnings": []}
    )


_ROWS = {"data": [{"tariff_id": "tauron-dystrybucja_b21_2026", "name": "x", "value": 1, "effective_from": "2026-01-01T00:00:00.000Z"}]}


@respx.mock
async def test_components_carry_the_ure_decision_number():
    respx.get(f"{BASE}/api/v1/prices").mock(
        return_value=_prices_with([{"source": "bip.ure.gov.pl", "dataset": "ure_tariffs", "notice": NOTICE}], _offer("tauron-dystrybucja_b21_2026"))
    )
    respx.get(f"{BASE}/api/v1/tariffs/components").mock(return_value=httpx.Response(200, json=_ROWS))
    by_code = await server.get_tariff_components(dso="Tauron", tariff="B21")
    by_id = await server.get_tariff_components("tauron-dystrybucja_b21_2026")
    for result in (by_code, by_id):
        assert result["source"]["decision_number"] == "DRE.WRE.4211.54.8.2025.ASa1"
        assert result["source"]["decision_date"] == "2025-12-17"


@respx.mock
async def test_two_decisions_in_one_response_give_no_source_rather_than_a_wrong_one():
    two = [
        {"dataset": "ure_tariffs", "notice": NOTICE},
        {"dataset": "ure_tariffs", "notice": NOTICE.replace("54.8", "99.1")},
    ]
    respx.get(f"{BASE}/api/v1/prices").mock(return_value=_prices_with(two, _offer("tauron-dystrybucja_b21_2026")))
    respx.get(f"{BASE}/api/v1/tariffs/components").mock(return_value=httpx.Response(200, json=_ROWS))
    result = await server.get_tariff_components("tauron-dystrybucja_b21_2026")
    assert result["status"] == "ok"
    assert result["source"] is None


@respx.mock
async def test_tariff_ids_tie_the_right_decision_to_the_tariff():
    """22.12 (R7): the API says which tariffs each attribution covers, and where the PDF is."""
    two = [
        {"dataset": "ure_tariffs", "notice": NOTICE.replace("54.8", "99.1"), "document_url": "https://bip.ure.gov.pl/b.pdf", "tariff_ids": ["other_b21_2026"]},
        {"dataset": "ure_tariffs", "notice": NOTICE, "document_url": "https://bip.ure.gov.pl/a.pdf", "tariff_ids": ["tauron-dystrybucja_b21_2026"]},
    ]
    respx.get(f"{BASE}/api/v1/prices").mock(return_value=_prices_with(two, _offer("tauron-dystrybucja_b21_2026")))
    respx.get(f"{BASE}/api/v1/tariffs/components").mock(return_value=httpx.Response(200, json=_ROWS))
    source = (await server.get_tariff_components("tauron-dystrybucja_b21_2026"))["source"]
    assert source["decision_number"] == "DRE.WRE.4211.54.8.2025.ASa1" and source["document_url"] == "https://bip.ure.gov.pl/a.pdf"


_GLOSSARY = {"summary": {"variable_total_pln_per_kwh": "Sum of every per-kWh rate.", "not_included": "Not in summary: the capacity fee "
                         "(see /api/v1/electricity/regulated-fees) and every component with an excluded_reason."},
             "excluded_reason": {"NATIONAL_RATE_USED": {"en": "National rate replaces the tariff's copy."},
                                 "NOT_ADDITIVE": {"en": "Cannot be summed."}}}
_ROWS_NATIONAL = {"data": [dict(_ROWS["data"][0], excluded_reason="NATIONAL_RATE_USED")]}


@pytest.fixture(autouse=True)
def _fresh_glossary():
    server._glossary_cache.clear()
    yield
    server._glossary_cache.clear()


@respx.mock
async def test_components_carry_the_api_summary_on_both_paths():
    respx.get(f"{BASE}/api/v1/prices").mock(return_value=_prices(_offer("tauron-dystrybucja_b21_2026")))
    respx.get(f"{BASE}/api/v1/tariffs/components").mock(return_value=httpx.Response(200, json=_ROWS_NATIONAL))
    respx.get(f"{BASE}/glossary.json").mock(return_value=httpx.Response(200, json=_GLOSSARY))
    for result in (
        await server.get_tariff_components(dso="Tauron", tariff="B21"),
        await server.get_tariff_components("tauron-dystrybucja_b21_2026"),
    ):
        assert result["summary"]["power_total_pln_per_kw_month"] == 18.71
        note = result["summary_note"]
        assert "NATIONAL_RATE_USED: National rate replaces" in note and "see get_regulated_fees" in note
        assert "NOT_ADDITIVE" not in note  # only the codes this result carries


@respx.mock
async def test_glossary_unavailable_gives_no_note_rather_than_a_stale_copy():
    respx.get(f"{BASE}/api/v1/prices").mock(return_value=_prices(_offer("tauron-dystrybucja_b21_2026")))
    respx.get(f"{BASE}/api/v1/tariffs/components").mock(return_value=httpx.Response(200, json=_ROWS_NATIONAL))
    respx.get(f"{BASE}/glossary.json").mock(return_value=httpx.Response(503))
    result = await server.get_tariff_components("tauron-dystrybucja_b21_2026")
    assert result["summary"]["power_total_pln_per_kw_month"] == 18.71 and result["summary_note"] is None


@respx.mock
async def test_no_served_offer_gives_null_summary_not_a_guess():
    respx.get(f"{BASE}/api/v1/prices").mock(return_value=_prices())
    respx.get(f"{BASE}/api/v1/tariffs/components").mock(return_value=httpx.Response(200, json=_ROWS))
    result = await server.get_tariff_components("tauron-dystrybucja_b21_2026")
    assert result["status"] == "ok"
    assert result["summary"] is None and result["summary_note"] is None


@respx.mock
async def test_unparseable_id_gives_null_summary():
    respx.get(f"{BASE}/api/v1/tariffs/components").mock(
        return_value=httpx.Response(200, json={"data": [{"tariff_id": "legacy-id", "name": "x", "value": 1}]})
    )
    result = await server.get_tariff_components("legacy-id")
    assert result["summary"] is None


async def test_an_error_result_reaches_the_client_with_is_error_true():
    """QA W3-001: a structured error must not look like a successful call to the MCP client."""
    result = await server.mcp.call_tool("resolve_operator", {"query": "zzzz-no-such-operator-qq"})
    assert result.is_error is True and '"status": "error"' in result.content[0].text


@respx.mock
async def test_a_404_carries_the_api_reason_not_just_the_path():
    """QA W3-004: an unknown operator said only 'resource not found: /api/v1/prices'."""
    respx.get(f"{BASE}/api/v1/prices").mock(return_value=httpx.Response(404, json={"warnings": [
        {"code": "operator_not_found", "message": "No operator matches 'Nieistniejacy'."}]}))
    result = await server.get_prices(dso="Nieistniejacy", tariff="G11")
    assert result["error_code"] == "NOT_FOUND" and result["message"] == "No operator matches 'Nieistniejacy'."


@respx.mock
async def test_get_prices_drops_symbols_from_names_and_points_to_resolve_operator():
    """QA 22.12 (S57, S61)."""
    route = respx.get(f"{BASE}/api/v1/prices").mock(return_value=httpx.Response(404, json={"message": "operator_not_found"}))
    out = await server.get_prices(dso="Stoen ⚡", tariff="G11")
    assert route.calls.last.request.url.params["dso"] == "Stoen"
    assert out["error_code"] == "NOT_FOUND" and out["example_valid_call"].startswith("resolve_operator(")


@respx.mock
async def test_the_asked_date_reaches_the_component_list():
    """22.12: Tauron C11s for 2025-07-01 listed the subscription fee as ended (2026-10-01) beside a correct 2025 summary."""
    respx.get(f"{BASE}/api/v1/prices").mock(return_value=_prices(_offer("tauron-dystrybucja_c11s_2025")))
    components = respx.get(f"{BASE}/api/v1/tariffs/components").mock(
        return_value=httpx.Response(200, json={"data": [{"tariff_id": "tauron-dystrybucja_c11s_2025", "name": "x", "value": 1}]})
    )
    await server.get_tariff_components(dso="TAURON Dystrybucja", tariff="C11s", date="2025-07-01")
    assert components.calls.last.request.url.params["date"] == "2025-07-01"
    await server.get_tariff_components(dso="TAURON Dystrybucja", tariff="C11s")
    assert "date" not in components.calls.last.request.url.params


@respx.mock
async def test_a_date_beside_a_bare_tariff_id_reaches_the_summary():
    """Nexa 22.12: tariff_id + date answered with the tariff's start date (2025-01-01), or with no summary and source at all."""
    prices = respx.get(f"{BASE}/api/v1/prices").mock(return_value=_prices(_offer("tauron-dystrybucja_c11s_2025")))
    respx.get(f"{BASE}/api/v1/tariffs/components").mock(return_value=httpx.Response(200, json={"data": [
        {"tariff_id": "tauron-dystrybucja_c11s_2025", "name": "x", "value": 1, "effective_from": "2025-01-01T00:00:00"}]}))
    out = await server.get_tariff_components(tariff_id="tauron-dystrybucja_c11s_2025", date="2025-07-01")
    assert [c.request.url.params["date"] for c in prices.calls] == ["2025-07-01"]
    assert out["resolved_tariff_id"] == "tauron-dystrybucja_c11s_2025"
