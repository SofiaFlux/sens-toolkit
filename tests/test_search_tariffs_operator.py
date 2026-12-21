"""M56 (QA Nexa 14.12): search_tariffs(operator=...) returned the same list as without an operator."""
import httpx
import pytest
import respx

from sens_mcp import discovery, server

API = "https://api.getsens.energy/api/v1"


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    monkeypatch.setenv("SENS_API_KEY", "k")
    monkeypatch.setenv("SENS_MCP_NO_UPDATE_CHECK", "1")
    server._client = None
    yield
    server._client = None


def _row(op, code, year, zones=1):
    slug = op.split()[0].lower()
    return {"tariff_id": f"{slug}_{code.lower()}_{year}", "operator_name": op, "operator_type": "OSD", "tariff_code": code, "zone_count": zones}


STOEN = "Stoen Operator Spółka z ograniczoną odpowiedzialnością"


def test_big_five_match_their_legal_name_in_the_catalog():
    codes = {STOEN: {"C11", "C12a"}, "TAURON Dystrybucja S.A.": {"C11", "C13"}}
    assert discovery.operator_codes("Stoen Operator Sp. z o.o.", codes) == {"C11", "C12a"}


def test_small_operator_needs_its_exact_name():
    codes = {"Zakład Energetyczny Alfa": {"G11"}, "Zakład Energetyczny Beta": {"G12"}}
    assert discovery.operator_codes("Zakład Energetyczny Alfa", codes) == {"G11"}
    assert discovery.operator_codes("Zakład Energetyczny Gamma", codes) is None


@respx.mock
async def test_filter_paginates_and_keeps_newest_year_only():
    page0 = [_row(STOEN, "C11", 2026)] + [_row("Other OSD", "C21", 2026)] * 999
    page1 = [_row(STOEN, "C12a", 2026, zones=2), _row(STOEN, "C31em", 2024), _row("Third OSD", "C99x", 2026)]
    respx.get(f"{API}/tariffs", params={"page": "0"}).mock(return_value=httpx.Response(200, json={"data": page0, "total": 1003}))
    respx.get(f"{API}/tariffs", params={"page": "1"}).mock(return_value=httpx.Response(200, json={"data": page1, "total": 1003}))
    result = await server.search_tariffs(customer_type="small_business", operator="Stoen Operator")
    codes = {t["code"]: t["zones"] for t in result["tariffs"]}
    assert set(codes) == {"C11", "C12a"}  # C31em only in 2024, C21/C99x belong to others
    assert codes["C12a"] == 2
    assert "note" not in result


@respx.mock
async def test_without_catalog_the_filter_is_not_applied_and_says_so():
    respx.get(f"{API}/tariffs").mock(return_value=httpx.Response(500))
    result = await server.search_tariffs(customer_type="home", operator="Stoen Operator")
    assert result["status"] == "ok" and "not applied" in result["note"]


@respx.mock
async def test_next_year_codes_say_from_when_and_current_ones_stay():
    """F2-4 (QA 20.12): in December the 2027 tariff's new code (G12Aktywna) is listed with available_from; 2026 codes still in force stay."""
    rows = [_row(STOEN, "G11", 2026), _row(STOEN, "G12", 2026, zones=2),
            dict(_row(STOEN, "G11", 2027), effective_from="2099-01-01"), dict(_row(STOEN, "G12Aktywna", 2027, zones=2), effective_from="2099-01-01")]
    respx.get(f"{API}/tariffs").mock(return_value=httpx.Response(200, json={"data": rows, "total": len(rows)}))
    result = await server.search_tariffs(customer_type="home", operator="Stoen Operator")
    got = {t["code"]: t.get("available_from") for t in result["tariffs"]}
    assert got == {"G11": None, "G12": None, "G12Aktywna": "2099-01-01"}
