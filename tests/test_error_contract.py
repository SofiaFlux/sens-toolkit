"""M54 (QA Nexa 13.12): every error an agent can hit is structured (status, error_code), also schema errors."""
import json

import httpx
import pytest
import respx
from mcp.shared.memory import create_connected_server_and_client_session

from sens_mcp import server

API = "https://api.getsens.energy/api/v1"


@pytest.fixture(autouse=True)
def _fresh_client(monkeypatch):
    monkeypatch.setenv("SENS_API_KEY", "test-key-123")
    monkeypatch.setenv("SENS_BASE_URL", "https://api.getsens.energy")
    server._client = None
    yield
    server._client = None


async def _call(name, args):
    async with create_connected_server_and_client_session(server.mcp._mcp_server) as session:
        res = await session.call_tool(name, args)
    return res.isError, json.loads(res.content[0].text)


@pytest.mark.parametrize("name,args,field", [
    ("search_tariffs", {"customer_type": "firma"}, "customer_type"),
    ("search_tariffs", {"customer_type": "home", "zone_preference": "night"}, "zone_preference"),
    ("get_prices", {"tariff": "G11"}, "dso"),
    ("get_prices", {"dso": "Stoen", "tariff": "G11", "size": 100000}, "size"),
    ("get_prices", {"dso": "Stoen", "tariff": "G11", "page": -1}, "page"),
])
async def test_schema_errors_are_structured(name, args, field):
    is_error, body = await _call(name, args)
    assert is_error
    assert body["status"] == "error" and body["error_code"] == "INVALID_ARGUMENT"
    assert field in [f["field"] for f in body["fields"]]
    assert "pydantic.dev" not in json.dumps(body)


async def test_literal_error_lists_allowed_values():
    _, body = await _call("search_tariffs", {"customer_type": "firma"})
    assert "small_business" in body["fields"][0]["allowed"]


async def test_unknown_tool_is_structured():
    is_error, body = await _call("get_pricez", {})
    assert is_error and body["error_code"] == "UNKNOWN_TOOL"
    assert "get_prices" in body["suggestions"]["available_tools"]


@respx.mock
async def test_bad_request_message_is_not_json_in_json():
    respx.get(f"{API}/tariffs").mock(return_value=httpx.Response(200, json={"data": []}))
    respx.get(f"{API}/prices").mock(return_value=httpx.Response(400, json={"status": 400, "message": "annual_kwh must be positive"}))
    result = await server.get_prices(dso="Stoen", tariff="G11", annual_kwh=-5)
    assert result["error_code"] == "BAD_REQUEST"
    assert result["message"].endswith("annual_kwh must be positive")
    assert "{" not in result["message"]


@respx.mock
async def test_unknown_tariff_code_gets_suggestions():
    respx.get(f"{API}/tariffs").mock(return_value=httpx.Response(200, json={"data": [{"tariff_code": "G12"}, {"tariff_code": "G12w"}]}))
    respx.get(f"{API}/prices").mock(return_value=httpx.Response(200, json={
        "meta": {"mode": "party_sheet", "date": "2026-12-14", "resolved": {"dso": "Stoen", "tariff": "G12x"}},
        "offers": [], "warnings": [{"code": "no_effective_tariff", "message": "none"}]}))
    result = await server.get_prices(dso="Stoen", tariff="G12x")
    assert result["status"] == "ok"
    assert "G12" in result["suggestions"]["did_you_mean"]


@respx.mock
async def test_known_code_without_offers_gets_no_suggestion():
    respx.get(f"{API}/tariffs").mock(return_value=httpx.Response(200, json={"data": [{"tariff_code": "G11"}]}))
    respx.get(f"{API}/prices").mock(return_value=httpx.Response(200, json={
        "meta": {"mode": "party_sheet", "date": "2027-01-15", "resolved": {"dso": "Stoen", "tariff": "G11"}},
        "offers": [], "warnings": [{"code": "no_effective_tariff", "message": "none"}]}))
    result = await server.get_prices(dso="Stoen", tariff="G11", date="2027-01-15")
    assert "suggestions" not in result


@respx.mock
async def test_missing_key_remediation_is_client_neutral():
    respx.get(f"{API}/tariffs").mock(return_value=httpx.Response(401))
    respx.get(f"{API}/prices").mock(return_value=httpx.Response(401))
    result = await server.get_prices(dso="Stoen", tariff="G11")
    assert result["error_code"] == "UNAUTHORIZED"
    assert "Cursor" not in result["remediation"] and "SENS_API_KEY" in result["remediation"]
