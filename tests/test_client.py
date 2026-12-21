import asyncio

import httpx
import respx

from sens_mcp.client import SensClient


def test_headers_include_client_type_for_cost_analysis():
    """X-Client-Type: mcp tags all sens_mcp-originated traffic so the API gateway's
    RateLimitingService can record which usage came through the MCP server, for later
    cost/usage analysis (rate-limit values themselves are unaffected)."""
    client = SensClient(base_url="https://api.getsens.energy", api_key="k")

    headers = client._headers()

    assert headers["X-Client-Type"] == "mcp"
    assert headers["Accept"] == "application/json"
    assert headers["X-API-KEY"] == "k"


@respx.mock
async def test_metadata_refresh_retries_after_transient_failure():
    """Regression test: a failed _refresh_metadata() call used to set
    _known_tariff_codes = [] (which is `is not None`), permanently
    disabling all future retries for the client's lifetime. It should
    instead leave the field as None so a later call can succeed.
    """
    client = SensClient(base_url="https://api.getsens.energy", api_key="k")

    route = respx.get("https://api.getsens.energy/api/v1/tariffs").mock(
        side_effect=httpx.ConnectError("boom")
    )

    await client.ensure_metadata()
    assert client._known_tariff_codes is None
    assert client.known_tariff_codes == []
    assert route.call_count == 1

    # Now let it succeed - a later call must actually retry, not short-circuit.
    route.side_effect = None
    route.return_value = httpx.Response(200, json={"items": [{"tariff_code": "G11"}]})

    await client.ensure_metadata()
    assert client._known_tariff_codes == ["G11"]
    assert route.call_count == 2

    await client.aclose()


@respx.mock
async def test_metadata_refresh_reads_live_api_data_envelope():
    """The deployed /api/v1/tariffs collection uses the public `data` envelope.
    Metadata refresh must not silently cache an empty catalog when that envelope is used.
    """
    client = SensClient(base_url="https://api.getsens.energy", api_key="k")
    respx.get("https://api.getsens.energy/api/v1/tariffs").mock(
        return_value=httpx.Response(
            200,
            json={"data": [{"tariff_code": "G12as"}, {"tariff_code": "C11em"}]},
        )
    )

    await client.ensure_metadata()

    assert client.known_tariff_codes == ["C11em", "G12as"]
    await client.aclose()


@respx.mock
async def test_aclose_awaits_cancelled_background_task():
    """Regression test: aclose() used to cancel the background metadata task
    and immediately close the shared httpx client on the next line, without
    awaiting the cancellation - racing a still in-flight request against
    client teardown. aclose() must complete without raising.
    """
    client = SensClient(base_url="https://api.getsens.energy", api_key="k")

    async def slow_response(request):
        await asyncio.sleep(0.2)
        return httpx.Response(200, json={"items": []})

    respx.get("https://api.getsens.energy/api/v1/tariffs").mock(side_effect=slow_response)

    client.start_background_refresh()
    assert client._metadata_task is not None

    await client.aclose()

    assert client._metadata_task.done()
    assert client._client is None


def test_api_error_message_is_plain_text_and_capped():
    """F3-3/F1-17 (QA 20.12): Tomcat's HTML error page and a 5000-char echo reached the agent whole."""
    from sens_mcp.client import SensApiError
    html = "<!doctype html><html><head><style>body{x}</style></head><body><h1>HTTP Status 400 – Bad Request</h1></body></html>"
    assert SensApiError("BAD_REQUEST", html).message == "HTTP Status 400 – Bad Request"
    long = SensApiError("BAD_REQUEST", "x" * 5000).message
    assert len(long) < 420 and long.endswith("(truncated)")
