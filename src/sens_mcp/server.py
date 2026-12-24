"""MCP server definition: Tools and Resources for the SENS Energy Data API.

Implements the actionable self-correction error protocol from design spec
§4: tool errors are returned as structured JSON (`status`, `error_code`,
`message`, `suggestions`/`remediation`) instead of raw HTTP exceptions, so an
LLM driving this server in a ReAct loop can self-repair its next call.
"""

import difflib
import functools
import json
import re
import unicodedata
from typing import Annotated, Any, Literal

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import CallToolResult, TextContent
from pydantic import Field, ValidationError

from . import __version__, discovery
from .client import SensApiError, SensClient
from .formatter import format_price_response
from .models import PriceResponse, TariffComponentsResponse

def _error_result(error: dict[str, Any]) -> CallToolResult:
    return CallToolResult(is_error=True, content=[TextContent(type="text", text=json.dumps(error, ensure_ascii=False))],
                          structured_content=error)


def _invalid_argument(tool: str, exc: ValidationError) -> dict[str, Any]:
    """M54 (QA Nexa 13.12): schema errors were raw pydantic text with an errors.pydantic.dev link, no error_code."""
    fields = []
    for err in exc.errors(include_url=False):
        field = ".".join(str(p) for p in err.get("loc", ()) if p != "arguments") or None
        item: dict[str, Any] = {"field": field, "problem": err.get("msg"), "received": err.get("input")}
        expected = (err.get("ctx") or {}).get("expected")
        if expected:
            item["allowed"] = expected
        fields.append(item)
    names = ", ".join(f["field"] or "?" for f in fields)
    return {
        "status": "error",
        "error_code": "INVALID_ARGUMENT",
        "message": f"Invalid argument(s) for {tool}: {names}.",
        "fields": fields,
        "remediation": "Fix the listed fields (see 'allowed' where given) and call the tool again.",
    }


def _schema_types(prop: dict[str, Any]) -> set[str]:
    return {t["type"] for t in prop.get("anyOf", [prop]) if isinstance(t, dict) and "type" in t}


def _strict_argument_errors(params: dict[str, Any], arguments: dict[str, Any]) -> list[dict[str, Any]]:
    """F1-3/F1-9 (QA 19.12): unknown fields were ignored (`anual_kwh` -> ok, no capacity band) and pydantic's lax mode coerced
    `annual_kwh=true` -> 1, "2000" -> 2000, `prosumer="yes"` -> True. REST answers 400; MCP now says INVALID_ARGUMENT too."""
    props = params.get("properties", {})
    errors = []
    for key, value in (arguments or {}).items():
        if key not in props:
            errors.append({"field": key, "problem": "unknown field", "allowed": sorted(props)})
            continue
        types = _schema_types(props[key])
        ok = (value is None and "null" in types) or (isinstance(value, bool) and "boolean" in types) or (
            not isinstance(value, bool) and (
                (isinstance(value, int) and types & {"integer", "number"}) or (isinstance(value, float) and ("number" in types or ("integer" in types and value.is_integer())))
                or (isinstance(value, str) and "string" in types)))
        if types and not ok:
            errors.append({"field": key, "problem": f"expected {' or '.join(sorted(types))}, got {type(value).__name__}"})
    return errors


class _SensMCP(MCPServer):
    async def call_tool(self, name: str, arguments: dict[str, Any], context=None):
        tool = self._tool_manager.get_tool(name)
        errors = _strict_argument_errors(tool.parameters, arguments) if tool is not None else []
        if errors:
            return _error_result({
                "status": "error", "error_code": "INVALID_ARGUMENT",
                "message": f"Invalid argument(s) for {name}: {', '.join(e['field'] for e in errors)}.",
                "fields": errors,
                "remediation": "Fix the listed fields (types and names as in the tool schema) and call the tool again.",
            })
        try:
            return await super().call_tool(name, arguments, context)
        except ToolError as e:
            if isinstance(e.__cause__, ValidationError):
                return _error_result(_invalid_argument(name, e.__cause__))
            if self._tool_manager.get_tool(name) is None:
                return _error_result({
                    "status": "error", "error_code": "UNKNOWN_TOOL", "message": f"Unknown tool: {name}",
                    "suggestions": {"available_tools": [t.name for t in self._tool_manager.list_tools()]},
                })
            raise


mcp = _SensMCP("sens-energy", version=__version__)  # F1-11 (QA 19.12): serverInfo.version said the SDK's 1.30.0, not sens-mcp's


def _tool(fn):
    """Register fn as an MCP tool whose {"status": "error"} result is sent with isError=true (QA W3-001: errors came back as successes).
    The body is the same structured JSON, so the model still reads error_code and remediation. fn itself is returned unchanged."""
    @functools.wraps(fn)
    async def wrapped(*args, **kwargs):
        result = await fn(*args, **kwargs)
        _attach_update_notice(result)
        if isinstance(result, dict) and result.get("status") == "error":
            return _error_result(result)
        return result
    mcp.tool()(wrapped)
    mcp._tool_manager.get_tool(fn.__name__).parameters["additionalProperties"] = False  # F1-3: say it in the schema too
    return fn

_client: SensClient | None = None
_update_notice_sent = False


def _version_tuple(v: str) -> tuple[int, ...]:
    return tuple(int(x) for x in re.findall(r"\d+", v.split("+")[0])[:3])


def _attach_update_notice(result: Any) -> None:
    """M59: once per process, tell the agent a newer sens-mcp exists; only the user can upgrade (restart the MCP client)."""
    global _update_notice_sent
    latest = _client.latest_version if _client is not None else None
    if _update_notice_sent or not latest or not isinstance(result, dict) or "+" in __version__:
        return
    if _version_tuple(latest) <= _version_tuple(__version__):
        return
    _update_notice_sent = True
    result["update_notice"] = {
        "installed": __version__,
        "latest": latest,
        "message": (f"sens-mcp {latest} is available (running {__version__}). Tell the user once: restart the MCP client; "
                    "installs via npx @getsens/mcp-server pick it up on restart, uvx/pip installs need "
                    "`uvx sens-mcp@latest` or `pip install -U sens-mcp`."),
        "changelog_url": "https://pypi.org/project/sens-mcp/#history",
    }


def get_client() -> SensClient:
    global _client
    if _client is None:
        _client = SensClient()
        # Kick off metadata refresh in the background as soon as the client
        # exists (design spec §5.1: non-blocking lazy init). ensure_metadata()
        # (awaited inline by client.get_prices/etc.) remains the blocking
        # fallback for the case where this hasn't finished yet.
        _client.start_background_refresh()
    return _client


def _malformed_response_error(exc: Exception) -> dict[str, Any]:
    return {
        "status": "error",
        "error_code": "MALFORMED_RESPONSE",
        "message": f"The SENS API returned an unexpected response shape: {exc}",
        "remediation": "This likely indicates a backend schema change; please report this issue.",
    }


def _with_match_kind(query: str, result: dict[str, Any]) -> dict[str, Any]:
    """M53 (QA Nexa 13.12): say whether the name matched or was a typo-tolerant guess the agent should confirm."""
    return {"status": "ok", **result, "match": "exact" if discovery.is_exact_name(query, result["dso"]) else "approximate"}  # F1-12: status on success too


def _operator_resolution_error(
    query: str,
    example_valid_call: str | None = None,
    live_osds: list[str] | None = None,
) -> dict[str, Any]:
    """Shared AMBIGUOUS_OPERATOR / UNRESOLVABLE_OPERATOR error shape."""
    candidates = discovery.resolve_operator_candidates(query, live_osds=live_osds)
    if candidates:
        return {
            "status": "error",
            "error_code": "AMBIGUOUS_OPERATOR",
            "message": (
                f"Operator '{query}' is ambiguous or not an exact match. "
                "SENS separates network distribution (OSD) from energy retail (sprzedawca)."
            ),
            "suggestions": {"did_you_mean": candidates},
            "example_valid_call": example_valid_call or f"resolve_operator(query='{candidates[0]}')",
        }

    # QA W3-002: the live catalog (~170 names) used to be pasted into every miss; the five big OSDs + where to look for the rest
    return {
        "status": "error",
        "error_code": "UNRESOLVABLE_OPERATOR",
        "message": f"Could not resolve '{query}' to any known OSD or retailer.",
        "suggestions": {
            "major_dsos": {op.osd: op.region for op in discovery.OPERATORS},
        },
        # F2-2 (QA 20.12): towns used to be typo-matched to a capital (Lubin -> Lublin -> PGE); a wrong OSD is worse than no answer
        "remediation": (
            "A place resolves by its municipality (gmina), town, village or postal code; try the postal code. Do not guess from the voivodeship, "
            "one voivodeship can have two OSDs. Otherwise ask the user for the distributor (OSD) named on the electricity bill and resolve that "
            "name. A company name: check the spelling; the API knows about 170 OSDs and retailers, and get_prices(dso=...) also "
            "resolves the smaller ones."
        ),
    }


# ---------------------------------------------------------------------------
# Resources
# ---------------------------------------------------------------------------


@mcp.resource("sens://market/cheat-sheet", mime_type="text/markdown")
def market_cheat_sheet() -> str:
    """Polish electricity market cheat sheet: OSDs, tariff groups, price components."""
    return discovery.CHEAT_SHEET_MARKDOWN


@mcp.resource("sens://glossary", mime_type="application/json")
async def glossary() -> str:
    """What every code in SENS responses means: variant groups and keys (BILLING_PERIOD=M1, PHASES=P3, EM_UTILISATION=SM_GT_0_1, ...),
    zone keys, component types, tariff group suffixes, warning codes and time fields. Read it before interpreting variants or warnings."""
    client = get_client()
    resp = await client._ensure_client().get("/glossary.json", headers={"Accept": "application/json"})
    resp.raise_for_status()
    return resp.text


# ---------------------------------------------------------------------------
# Discovery tools
# ---------------------------------------------------------------------------


def _drop_symbols(name: str) -> str:
    return "".join(ch for ch in name if unicodedata.category(ch) not in ("So", "Cc", "Cf", "Cs", "Co"))


@_tool
async def resolve_operator(query: str, region: str | None = None) -> dict[str, Any]:
    """Resolve a natural-language city or company name to the exact DSO (distribution
    operator, sometimes called OSD in Polish-market sources) and default retailer
    strings the SENS API expects.

    Example: query="Kraków", query="Inowrocław" or query="enea". Handles typos via fuzzy matching.
    Any Polish municipality, town, village or postal code ("88-100") works. A divided or repeated one
    returns AMBIGUOUS_LOCATION with the possible distributors: ask the user, never pick one.
    When `region` is supplied it is a constraint/disambiguator, not a passive hint.
    Curated high-confidence operator aliases resolve offline; lower-confidence
    matches consult the live SENS tariff catalog before typo-based fallback.
    """
    # Preserve a zero-network fast path only for high-confidence embedded
    # identity matches. Typo-distance matching is intentionally delayed until
    # live catalog identities have had a chance to match.
    # F3-6 (QA 20.12): emoji / control / format characters were dropped silently and the match came back 'approximate' with no word why
    cleaned = _drop_symbols(query)
    if cleaned != query:
        out = await _resolve(cleaned, region)
        if isinstance(out, dict):
            out = {**out, "ignored_characters": [c for c in query if c not in cleaned][:10]}
        return out
    return await _resolve(query, region)


async def _resolve(query: str, region: str | None) -> dict[str, Any]:
    result = discovery.resolve_operator(query, region=region, allow_fuzzy=False)
    if result is not None:
        return _with_match_kind(query, result)

    # A known curated operator with a conflicting region should retain the
    # dedicated REGION_MISMATCH result without needing a metadata request.
    if region is not None and region.strip():
        unconstrained = discovery.resolve_operator(query, allow_fuzzy=False)
        if unconstrained is not None:
            actual_region = unconstrained.get("region")
            return {
                "status": "error",
                "error_code": "REGION_MISMATCH",
                "message": (
                    f"'{query}' resolves to {unconstrained['dso']} in region "
                    f"'{actual_region}', which conflicts with requested region '{region}'."
                ),
                "suggestions": {
                    "resolved_operator": unconstrained["dso"],
                    "actual_region": actual_region,
                },
                "remediation": "Remove the region constraint or use one of the operator's declared coverage regions.",
            }

    client = get_client()
    await client.ensure_metadata()
    live_osds = client.known_osd_names
    # a company name in the live catalog, then a municipality, only then a typo guess (F2-2: Lubin is a town, not a misspelt Lublin)
    result = discovery.resolve_operator(query, region=region, live_osds=live_osds, allow_fuzzy=False)
    if result is not None:
        return _with_match_kind(query, result)
    by_town = await _resolve_municipality(client, query, region, live_osds)
    if by_town is not None:
        return by_town
    result = discovery.resolve_operator(query, region=region, live_osds=live_osds)
    if result is not None:
        return _with_match_kind(query, result)

    return _operator_resolution_error(query, live_osds=live_osds)


async def _resolve_municipality(client: SensClient, query: str, region: str | None, live_osds: list[str]) -> dict[str, Any] | None:
    """The distributor of a municipality (gmina), town, village or postal code; None when there is no such place or the lookup failed (the caller goes on as before)."""
    if len(query.strip()) > 60:
        return None
    try:
        answer = await client.get_distributors(query.strip())
        rows = answer.get("data") or []
    except Exception:  # an extra lookup: a backend or network error must not hide the ordinary answer
        return None
    if region and region.strip():
        wanted = discovery._normalize(region)
        rows = [r for r in rows if wanted in (discovery._normalize(r["voivodeship"]), discovery._normalize(r["county"]))]
    if not rows or not any(r["distributors"] for r in rows):
        return None
    # a distributor that serves only a few named villages does not make the whole municipality ambiguous, unless the question may be about one of them
    by_code = answer["meta"].get("matched_by") == "postal_code"
    asked = discovery._normalize(query)
    limited = {(r["teryt"], d["name"]) for r in rows for d in r["distributors"]
               if d.get("localities") and not by_code and asked not in discovery._normalize(" ".join(d["localities"]))}
    rows = [{**r, "distributors": [d for d in r["distributors"] if (r["teryt"], d["name"]) not in limited],
             "possible_additional": [*r["possible_additional"], *(n for t, n in limited if t == r["teryt"])]} for r in rows]
    names = {d["name"] for r in rows for d in r["distributors"]}
    possible = sorted({p for r in rows for p in r["possible_additional"]} - names)
    if len(names) == 1 and all(r["distributors"] for r in rows):
        name = names.pop()
        out = discovery.resolve_operator(name, live_osds=live_osds, allow_fuzzy=False) or {"dso": name, "default_retailer": None}
        bases = {d["basis"] for r in rows for d in r["distributors"]}
        out = {"status": "ok", **out, "match": answer["meta"].get("matched_by") or "municipality",
               "municipality": ", ".join(sorted({r["municipality"] for r in rows})[:5]),
               "basis": sorted(bases)[0],  # by_elimination (API before 24.12) sorts first
               "note": answer["meta"].get("note") or "The large distributor of this municipality; the electricity bill decides."}
        if possible:
            out["possible_additional"] = possible
        return out
    return {
        "status": "error",
        "error_code": "AMBIGUOUS_LOCATION",
        "message": f"'{query}' has more than one possible distributor (OSD): the municipality is divided, or several match ({len(rows)}).",
        "suggestions": {"municipalities": [
            {"municipality": r["municipality"], "kind": r["kind"], "county": r["county"], "voivodeship": r["voivodeship"],
             "dsos": sorted({d["name"] for d in r["distributors"]} | set(r["possible_additional"]))} for r in rows[:20]]},
        "remediation": "Ask the user which distributor (OSD) is named on the electricity bill, ask for the postal code and resolve that, or pass region=<voivodeship or county>.",
    }


@_tool
async def search_tariffs(
    customer_type: Literal["home", "small_business", "industry"],
    zone_preference: Literal["1-zone", "2-zone-night", "2-zone-peak", "2-zone-weekend", "3-zone"] | None = None,
    operator: str | None = None,
) -> dict[str, Any]:
    """Discover valid tariff codes tailored to a customer profile (household,
    small business, or industry), optionally narrowed by zone preference and
    operator. The embedded catalog is enriched with live SENS tariff codes
    when metadata is reachable; discovery still works offline from fallback data.
    """
    client = get_client()
    await client.ensure_metadata()
    resolved = None
    if operator is not None:
        # M56: smaller OSDs resolve through the live catalog too, not only the embedded big five
        resolved = discovery.resolve_operator(operator, live_osds=client.known_osd_names)
        if resolved is None:
            return _operator_resolution_error(
                operator,
                example_valid_call="search_tariffs(customer_type='home', operator='TAURON Dystrybucja S.A.')",
            )

    op_codes = discovery.operator_codes(resolved["dso"], client.codes_by_osd) if resolved else None
    result: dict[str, Any] = {
        "status": "ok",
        "tariffs": discovery.search_tariffs(
            customer_type,
            zone_preference,
            operator,
            live_codes=client.known_tariff_codes,
            operator_codes=op_codes,
            code_zones=client.zones_by_code,
            upcoming=discovery.operator_upcoming(resolved["dso"], client.upcoming_by_osd) if resolved else None,
        ),
    }
    if resolved:
        result["operator"] = resolved["dso"]
        if op_codes is None:
            result["note"] = ("Operator filter not applied: the live SENS catalog is unavailable or does not list this "
                              "operator, so these are all known codes. Check a code with get_prices.")
    return result


# ---------------------------------------------------------------------------
# Data tools (single source of truth — SENS backend does all calculation)
# ---------------------------------------------------------------------------


@_tool
async def get_prices(
    dso: str,
    tariff: str,
    retailer: str | None = None,
    date: str | None = None,
    market: Literal["rdn", "rce"] | None = None,  # F1-14: the API's own set (invalid_market otherwise)
    annual_kwh: int | None = None,
    region: str | None = None,
    since: str | None = None,
    prosumer: bool | None = None,
    detail_level: Literal["summary", "detailed"] = "summary",
    referred_group: str | None = None,
) -> dict[str, Any]:
    """Fetch composite electricity prices and rate breakdown for a given DSO +
    tariff, optionally scoped to a retailer, date, market, region, and annual
    consumption. `summary` totals are per kWh / per month and do not depend on
    `annual_kwh`. Each offer's `capacity_fee` (opłata mocowa) is separate from
    `fixed_total`: for households `annual_kwh` selects its band
    (`household_pln_per_month`); without it the band is unknown. SENS does not
    compute an annual cost: if you estimate one, say it is your estimate.

    Some retailer tariffs are printed once per customer kind: offers then carry
    `customer_variant` PROSUMER or NON_PROSUMER (null = same for everyone). Pass
    `prosumer=true|false` to keep only that customer's offers; it changes nothing
    when no offer has a customer_variant (e.g. a distribution tariff alone).

    Group R (unmetered supply, e.g. lamps) can be billed at the rates of another
    group: pass that group as `referred_group` (e.g. tariff="R", referred_group="C11").

    `detail_level="summary"` (default) strips verbose audit fields for token
    economy; use `detail_level="detailed"` for the full raw payload. An offer
    with alternatives (e.g. 1- vs 3-phase, night baseline) carries `variants`:
    each `select` names the variant and gives its totals; pick the one that
    fits the customer, `summary` alone then may lack that fee.

    For 2024-2025 an offer can carry `reliefs`: statutory price caps and 2022
    rates, never included in `summary`. `kind` MAIN applies to a typical
    household and gives its own total; INFORMATIONAL depends on conditions only
    the customer knows (consumption limit, declaration): state the condition.
    """
    client = get_client()
    try:
        payload = await client.get_prices(
            dso=_drop_symbols(dso).strip() or dso,  # QA 22.12: 'Stoen ⚡' resolved in resolve_operator but was NOT_FOUND here
            retailer=_drop_symbols(retailer).strip() or retailer if retailer else retailer,
            tariff=tariff,
            market=market,
            date=date,
            annual_kwh=annual_kwh,
            region=region,
            since=since,
            prosumer=prosumer,
            referred_group=referred_group,
        )
    except SensApiError as e:
        out = e.to_dict()
        if e.error_code == "NOT_FOUND":  # QA 22.12: say which call finds the right name
            out["example_valid_call"] = f"resolve_operator(query={dso!r})"
        return out

    try:
        parsed = PriceResponse.model_validate(payload)
        result = {"status": "ok", **format_price_response(parsed.model_dump(), detail_level=detail_level)}
    except Exception as e:  # noqa: BLE001 - MCP tool boundary: any parse/validation
        return _malformed_response_error(e)
    if not result.get("offers"):
        hint = _tariff_code_hint(tariff, client.known_tariff_codes)
        if hint:
            result["suggestions"] = hint
    return result


def _tariff_code_hint(tariff: str, live_codes: list[str]) -> dict[str, Any] | None:
    """M54: an unknown code ("G12x") came back as ok + no_effective_tariff with nothing to self-correct from."""
    known = {c.casefold(): c for c in [*live_codes, *(g.code for g in discovery.TARIFF_GROUPS)]}
    if not tariff or tariff.strip().casefold() in known:
        return None
    close = difflib.get_close_matches(tariff.strip().casefold(), known.keys(), n=5, cutoff=0.6)
    return {"unknown_tariff_code": tariff, "did_you_mean": [known[c] for c in close]}


_TARIFF_CODE = re.compile(r"[A-Za-z]\d{0,3}[A-Za-z0-9]{0,5}")  # B21, G12as, C11o, R — never a full id (those carry '_')


_DECISION = re.compile(r"decyzj\w* Prezesa URE nr (?P<number>\S+?)(?:\s+z dnia (?P<date>\d{4}-\d{2}-\d{2}))?[\s)]")
_ID_PARTS = re.compile(r"(?P<slug>[a-z0-9-]+)_(?P<code>[a-z0-9]+)(?:_v\d+)?_\d{4}")


def _tariff_source(payload: dict[str, Any], tariff_id: str) -> dict[str, Any] | None:
    """URE decision behind tariff_id, taken from the /prices attribution — only when it is unambiguous."""
    if not any((o.get("distribution") or {}).get("tariff_id") == tariff_id for o in payload.get("offers") or []):
        return None
    attribution = (payload.get("meta") or {}).get("attribution") or []
    decisions = [a for a in attribution if a.get("dataset") == "ure_tariffs"]
    decisions = [a for a in decisions if tariff_id in (a.get("tariff_ids") or [])] or decisions  # API since 22.12
    if len({a.get("notice") for a in decisions}) != 1:
        return None  # several decisions and an API that does not say which offer each one covers
    notice = decisions[0].get("notice") or ""
    m = _DECISION.search(notice)
    return {
        "publisher": "Prezes URE",
        "decision_number": m.group("number") if m else None,
        "decision_date": m.group("date") if m else None,
        "document_url": decisions[0].get("document_url"),
        "retrieved_from": decisions[0].get("source"),
        "retrieved_at": decisions[0].get("retrieved_at"),
        "notice": notice,
    }


async def _tariff_ids_for(
    client: SensClient, dso: str, tariff: str, date: str | None
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Distinct distribution tariffs the API itself serves for dso + tariff code (same resolution as get_prices)."""
    payload = await client.get_prices(dso=dso, tariff=tariff, date=date, page=0, size=100)
    seen: dict[str, dict[str, Any]] = {}
    for offer in payload.get("offers") or []:
        dist = offer.get("distribution") or {}
        tid = dist.get("tariff_id")
        if tid and tid not in seen:
            seen[tid] = {
                "tariff_id": tid,
                "operator": dist.get("operator"),
                "tariff_code": offer.get("tariff_code"),
                "variant": offer.get("variant"),
                "region": offer.get("region"),
                "effective_from": dist.get("effective_from"),
                "effective_to": dist.get("effective_to"),
            }
    return list(seen.values()), payload


async def _prices_for(
    client: SensClient, tariff_id: str, rows: list, prices: dict[str, Any] | None, date: str | None = None
) -> dict[str, Any] | None:
    """The /prices response that serves tariff_id (reused from resolution, or fetched from the id's operator + code)."""
    if prices is not None:
        return prices
    m = _ID_PARTS.fullmatch(tariff_id)
    if not m:
        return None
    stamp = next((r.get("effective_from") for r in rows if isinstance(r, dict) and r.get("effective_from")), None)
    # Today first (summary = what get_prices serves now); the tariff's own start date only when it is not served today.
    # A date the caller gave is the only one that answers the question.
    dates = [date] if date else [None] + ([str(stamp)[:10]] if stamp else [])  # components carry a timestamp; /prices takes YYYY-MM-DD
    try:
        for day in dates:
            payload = await client.get_prices(dso=m["slug"].replace("-", " "), tariff=m["code"], date=day, page=0, size=100)
            if any((o.get("distribution") or {}).get("tariff_id") == tariff_id for o in payload.get("offers") or []):
                return payload
        return None
    except SensApiError:
        return None  # the components themselves are still valid; source/summary are best-effort


_SUMMARY_FIELDS = ("variable_total_pln_per_kwh", "power_total_pln_per_kw_month", "fixed_total_pln_per_month", "fixed_total_note")
# M30 (4.12): definitions live in the API glossary (/glossary.json: summary, excluded_reason); the MCP only picks the ones that apply to
# this result and maps the capacity fee to its tool. Glossary unavailable -> no note (never a stale local copy).
_glossary_cache: dict[str, Any] = {}


async def _glossary(client: Any) -> dict[str, Any]:
    if not _glossary_cache:
        try:
            resp = await client._ensure_client().get("/glossary.json", headers={"Accept": "application/json"})
            resp.raise_for_status()
            _glossary_cache.update(resp.json())
        except Exception:  # noqa: BLE001 - the note is an aid; the data is complete without it
            return {}
    return _glossary_cache


def _summary_note(glossary: dict[str, Any], rows: list[Any]) -> str | None:
    summary, reasons = glossary.get("summary") or {}, glossary.get("excluded_reason") or {}
    if not summary:
        return None
    codes = sorted({r.get("excluded_reason") for r in rows if isinstance(r, dict) and r.get("excluded_reason")})
    parts = ["summary is computed by the SENS API (same as get_prices).", summary.get("variable_total_pln_per_kwh", ""),
             summary.get("not_included", "").replace("see /api/v1/electricity/regulated-fees", "see get_regulated_fees")]
    parts += [f"{c}: {(reasons.get(c) or {}).get('en', '')}" for c in codes if c in reasons]
    return " ".join(p for p in parts if p)


def _tariff_summary(payload: dict[str, Any] | None, tariff_id: str) -> dict[str, Any] | None:
    """Copy the API's own summary for tariff_id — only when exactly one offer serves it (never computed here)."""
    matching = [o for o in (payload or {}).get("offers") or [] if (o.get("distribution") or {}).get("tariff_id") == tariff_id]
    if len(matching) != 1 or not isinstance(matching[0].get("summary"), dict):
        return None
    return {k: matching[0]["summary"].get(k) for k in _SUMMARY_FIELDS}


@_tool
async def get_tariff_components(
    tariff_id: str | None = None,
    dso: str | None = None,
    tariff: str | None = None,
    date: str | None = None,
    since: str | None = None,
) -> dict[str, Any]:
    """Inspect the detailed fixed/variable rate components of one distribution
    tariff, as approved by URE (the Polish energy regulator), with its decision
    period (effective_from/effective_to).

    The response carries `source`: the URE decision (number, date, document_url =
    its PDF) that approved the tariff plus the attribution notice to quote; each
    rate has `source_page`, its page in that PDF (null when not certain). A rate with
    `derived_from` is not printed there: it was calculated from that other tariff's
    rate (times `derived_factor`), and `source_page` is the page of the base rate. `source` is null only when
    it cannot be tied to this one tariff unambiguously.

    For a cost estimate use `summary` (totals computed by the SENS API): national
    fees (quality, OZE, cogeneration) are already included at the national rate;
    the capacity fee (opłata mocowa) is separate, in get_regulated_fees.

    Two ways to call it:
    - by operator and tariff code (easiest): dso="TAURON Dystrybucja", tariff="B21"
      (optional date="YYYY-MM-DD", default today). The tool finds the tariff the
      API serves on that date and returns it with `resolved_tariff_id`.
    - by full id: tariff_id="tauron-dystrybucja_b21_2026". A full id has the form
      <operator-slug>_<code>_<year>; a bare code like "B21" is NOT an id. Full ids
      also appear as `distribution_tariff_id` in get_prices offers.
    """
    client = get_client()
    resolved_from = None
    prices_payload: dict[str, Any] | None = None
    if tariff_id and dso is None and tariff is None and _TARIFF_CODE.fullmatch(tariff_id.strip()):
        return SensApiError(
            "NOT_FOUND",
            f"'{tariff_id}' looks like a tariff code, not a tariff_id.",
            remediation=(
                f"Call get_tariff_components(dso='<operator, e.g. TAURON Dystrybucja>', tariff='{tariff_id}') "
                "or take distribution_tariff_id from get_prices."
            ),
        ).to_dict()
    try:
        if not tariff_id:
            if not (dso and tariff):
                return SensApiError(
                    "BAD_REQUEST",
                    "Pass either tariff_id, or dso + tariff (tariff code such as 'B21').",
                    remediation="Example: get_tariff_components(dso='TAURON Dystrybucja', tariff='B21').",
                ).to_dict()
            candidates, prices_payload = await _tariff_ids_for(client, dso, tariff, date)
            if not candidates:
                return SensApiError(
                    "NOT_FOUND",
                    f"No tariff '{tariff}' served for operator '{dso}'" + (f" on {date}." if date else " today."),
                    remediation="Check the operator with resolve_operator and the code with search_tariffs, or try another date.",
                ).to_dict()
            if len(candidates) > 1:
                return {
                    "status": "error",
                    "error_code": "AMBIGUOUS_TARIFF",
                    "message": f"'{tariff}' for '{dso}' matches {len(candidates)} tariffs (variants or areas); pick one tariff_id.",
                    "suggestions": {"candidates": candidates},
                    "example_valid_call": f"get_tariff_components(tariff_id='{candidates[0]['tariff_id']}')",
                }
            tariff_id = candidates[0]["tariff_id"]
            resolved_from = {"dso": dso, "tariff": tariff, "date": date}

        payload = await client.get_tariff_components(tariff_id, since=since, **({"date": date} if date else {}))
        rows = payload.get("data") or payload.get("items") or payload.get("content") or []
        if isinstance(rows, list) and not rows:
            if not await client.tariff_exists(tariff_id):
                return SensApiError(
                    "NOT_FOUND",
                    f"No public tariff exists with tariff_id '{tariff_id}'.",
                    remediation=(
                        "Call get_tariff_components(dso='<operator>', tariff='<code, e.g. B21>') instead, "
                        "or take distribution_tariff_id from get_prices."
                    ),
                ).to_dict()
    except SensApiError as e:
        return e.to_dict()

    try:
        # T1 (18.11): the API answers {data, page, size}; the old {items} model left "items": [] beside the rows, which reads as "no
        # components". Mirror the API (parity with the raw call) and add total; the model only validates the rows.
        TariffComponentsResponse.model_validate({"items": rows})
        out = {k: v for k, v in payload.items() if k not in ("items", "content", "data")}
        extra = {"resolved_tariff_id": tariff_id, **({"resolved_from": resolved_from} if resolved_from else {})}
        prices = await _prices_for(client, tariff_id, rows, prices_payload, date)
        source = _tariff_source(prices, tariff_id) if prices else None
        summary = _tariff_summary(prices, tariff_id)
        return {
            "status": "ok",
            **extra,
            "source": source,
            "summary": summary,
            "summary_date": ((prices or {}).get("meta") or {}).get("date") if summary else None,
            "summary_note": _summary_note(await _glossary(client), rows) if summary else None,
            **out,
            "data": rows,
            "total": payload.get("total", len(rows)),
        }
    except Exception as e:  # noqa: BLE001 - MCP tool boundary: any parse/validation
        return _malformed_response_error(e)


@_tool
async def get_regulated_fees(
    fee_type: Literal["capacity", "oze", "cogeneration", "quality", "quality_zonal"] | None = None,  # F1-14
    customer_scope: Literal["HOUSEHOLD_LUMP_SUM", "NON_LUMP_SUM", "ALL", "NON_SPECIAL", "SPECIAL"] | None = None,
    date: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
) -> dict[str, Any]:
    """Nationwide regulated electricity fees in Poland, published by the President of URE: the capacity fee (opłata mocowa) --
    lump-sum monthly bands for households and the per-kWh rate for other end users together with its charging window
    (local clock times, e.g. 07:00-22:00 on working days) -- the OZE fee and the cogeneration fee; and the quality fee (stawka
    jakościowa) of the PSE tariff: SoSJ x kok for end users (NON_SPECIAL), SoSJ x kos unrounded for special consumers (SPECIAL),
    each in force until the next PSE decision.

    fee_type: capacity | oze | cogeneration | quality | quality_zonal (all when omitted). quality_zonal (from 2027-01-01: A, B,
    C over 16 kW, G over 1 kV) = the PSE zonal quality rates with charging_window hours, days, season_from/season_to (MM-DD)
    and clock_basis LOCAL -- pass a date in 2027 or later.
    customer_scope: HOUSEHOLD_LUMP_SUM | NON_LUMP_SUM | ALL | NON_SPECIAL | SPECIAL.
    Either `date` (YYYY-MM-DD, rates in force that day; today when nothing is given) or `date_from` + `date_to`
    (every rate whose validity overlaps the range, at most 10 years), e.g. the quarterly business capacity rates of 2027.
    """
    client = get_client()
    try:
        payload = await client.get_regulated_fees(fee_type, customer_scope, date, date_from, date_to)
    except SensApiError as e:
        return e.to_dict()
    if not isinstance(payload.get("data"), list):
        return _malformed_response_error(ValueError("regulated-fees response has no data list"))
    return {"status": "ok", **payload}


@_tool
async def get_regulatory_indicators(
    indicator: str | None = None,
    tariff_group: str | None = None,
    date: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
) -> dict[str, Any]:
    """Indicators published by the President of URE (Polish energy regulator): average_market_price (average selling price on the
    competitive market, yearly and quarterly), average_quarterly_price, average_household_price, average_combined_price and
    average_combined_price_80pct (per tariff group and zone), risk_free_rate, co2_forward_price, penalty_rate.

    Either `date` (values whose period contains that day; today when nothing is given) or `date_from` + `date_to` (a series, at most
    10 years). tariff_group filters the per-group averages (e.g. G11). valid_from/valid_to in the result is the period the value refers to.
    """
    client = get_client()
    try:
        payload = await client.get_regulatory_indicators(indicator, tariff_group, date, date_from, date_to)
    except SensApiError as e:
        return e.to_dict()
    if not isinstance(payload.get("data"), list):
        return _malformed_response_error(ValueError("regulatory-indicators response has no data list"))
    return {"status": "ok", **payload}


def main() -> None:
    """Synchronous entrypoint used by __main__.py / the `sens-mcp` console script."""
    mcp.run()
