import httpx
import pytest
import respx

from sens_mcp import client as client_mod
from sens_mcp.client import SensApiError, SensClient

URL = "https://api.getsens.energy/api/v1/regulated-fees"


@pytest.fixture
def slept(monkeypatch):
    waits = []

    async def fake_sleep(s):
        waits.append(s)

    monkeypatch.setattr(client_mod.asyncio, "sleep", fake_sleep)
    return waits


@respx.mock
async def test_429_waits_for_retry_after_then_succeeds(slept):
    route = respx.get(URL).mock(
        side_effect=[httpx.Response(429, headers={"Retry-After": "7"}), httpx.Response(200, json={"data": []})]
    )
    out = await SensClient(api_key="k")._request("GET", "/api/v1/regulated-fees")
    assert out == {"data": []} and route.call_count == 2 and slept == [7.0]


@respx.mock
async def test_429_without_header_waits_for_next_minute(slept, monkeypatch):
    monkeypatch.setattr(client_mod.time, "time", lambda: 960_020.0)  # 20 s into a minute
    respx.get(URL).mock(side_effect=[httpx.Response(429), httpx.Response(200, json={"data": []})])
    await SensClient(api_key="k")._request("GET", "/api/v1/regulated-fees")
    assert slept == [40.5]


@respx.mock
async def test_429_gives_up_within_budget_with_retry_hint(slept, monkeypatch):
    monkeypatch.setattr(client_mod.time, "time", lambda: 960_000.0)  # start of a minute -> 60.5 s wait
    route = respx.get(URL).mock(return_value=httpx.Response(429))
    with pytest.raises(SensApiError) as e:
        await SensClient(api_key="k")._request("GET", "/api/v1/regulated-fees")
    assert route.call_count == 2 and slept == [60.5]  # a second 60.5 s wait would exceed the 65 s budget
    assert e.value.error_code == "RATE_LIMITED" and "Retry this exact call" in e.value.remediation
