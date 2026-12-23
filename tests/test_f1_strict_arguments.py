"""F1-3/F1-9 (QA 19.12): unknown fields and coerced types used to pass silently."""
import json

import pytest

from sens_mcp.server import mcp


async def call(name, args):
    r = await mcp.call_tool(name, args)
    return getattr(r, "is_error", False), r


@pytest.mark.asyncio
@pytest.mark.parametrize("args, field", [
    ({"dso": "Tauron", "tariff": "G11", "anual_kwh": 2000}, "anual_kwh"),
    ({"dso": "Tauron", "tariff": "G11", "annual_kwh": True}, "annual_kwh"),
    ({"dso": "Tauron", "tariff": "G11", "annual_kwh": "2000"}, "annual_kwh"),
    ({"dso": "Tauron", "tariff": "G11", "prosumer": "yes"}, "prosumer"),
])
async def test_rejected(args, field):
    is_error, r = await call("get_prices", args)
    assert is_error
    body = json.loads(r.content[0].text)
    assert body["error_code"] == "INVALID_ARGUMENT" and body["fields"][0]["field"] == field


@pytest.mark.asyncio
async def test_valid_resolve_passes_and_schema_is_closed():
    is_error, _ = await call("resolve_operator", {"query": "Kraków", "region": None})
    assert not is_error
    assert all(t.input_schema.get("additionalProperties") is False for t in await mcp.list_tools())
