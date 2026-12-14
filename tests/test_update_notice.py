"""M59: a newer sens-mcp on PyPI is announced to the agent once per process."""
import json

import httpx
import pytest
import respx
from mcp.shared.memory import create_connected_server_and_client_session

from sens_mcp import server
from sens_mcp.client import PYPI_JSON_URL, SensClient


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    monkeypatch.setenv("SENS_API_KEY", "k")
    server._client = None
    server._update_notice_sent = False
    yield
    server._client = None
    server._update_notice_sent = False


async def _resolve(query):
    async with create_connected_server_and_client_session(server.mcp._mcp_server) as session:
        res = await session.call_tool("resolve_operator", {"query": query})
    return json.loads(res.content[0].text)


def _with_latest(monkeypatch, installed, latest):
    monkeypatch.setattr(server, "__version__", installed)
    server._client = SensClient(api_key="k")
    server._client.latest_version = latest


async def test_notice_once_when_pypi_is_newer(monkeypatch):
    _with_latest(monkeypatch, "0.3.6", "0.3.9")
    first = await _resolve("Kraków")
    second = await _resolve("Kraków")
    assert first["update_notice"]["latest"] == "0.3.9" and first["update_notice"]["installed"] == "0.3.6"
    assert "update_notice" not in second


@pytest.mark.parametrize("installed,latest", [("0.3.9", "0.3.9"), ("0.4.0", "0.3.9"), ("0+unknown", "0.3.9"), ("0.3.6", None)])
async def test_no_notice(monkeypatch, installed, latest):
    _with_latest(monkeypatch, installed, latest)
    assert "update_notice" not in await _resolve("Kraków")


def test_version_compares_numerically():
    assert server._version_tuple("0.3.10") > server._version_tuple("0.3.9")


@respx.mock
async def test_check_reads_pypi_and_survives_failure():
    c = SensClient(api_key="k")
    respx.get(PYPI_JSON_URL).mock(return_value=httpx.Response(200, json={"info": {"version": "9.9.9"}}))
    await c._check_latest_version()
    assert c.latest_version == "9.9.9"
    c2 = SensClient(api_key="k")
    respx.get(PYPI_JSON_URL).mock(side_effect=httpx.ConnectError("offline"))
    await c2._check_latest_version()
    assert c2.latest_version is None


def test_package_version_comes_from_metadata():
    from importlib.metadata import version
    import sens_mcp
    assert sens_mcp.__version__ == version("sens-mcp")
