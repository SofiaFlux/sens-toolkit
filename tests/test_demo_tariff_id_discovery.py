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
