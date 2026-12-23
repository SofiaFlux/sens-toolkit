"""Token-efficient Markdown & compact JSON formatters.

`detail_level="summary"` (the default for `get_prices`) strips verbose/audit
fields before the response is handed back to the LLM, per design spec
§3.1's token-economy note. `detail_level="detailed"` returns the full
payload unmodified.
"""

from __future__ import annotations

from typing import Any

# Fields stripped from each offer's `summary`/`supply`/`distribution`/`global`
# sub-objects (and from top-level `meta`) in summary mode — raw DB audit
# stamps and internal bookkeeping the LLM has no use for.
_AUDIT_FIELD_NAMES = {
    "source_value",
    "source_unit",
    "ingested_at",
    "raw",
    "internal_id",
    "row_hash",
    "created_at",
    "db_id",
}

# QA-032: in market modes the supply slot is not verbose tariff plumbing; it IS
# the requested product. Preserve exactly the market facts declared by the
# REST↔MCP parity contract while keeping ordinary tariff supply/distribution
# slots omitted in summary mode for token economy.
_MARKET_SUPPLY_FIELDS = {
    "source",
    "market",
    "series",
    "granularity",
    "currency_conversion",
    "points",  # QA-032 contract: the market series is the answer for rdn/rce; F3-5 (size) left to Adam's decision (21.12)
}


def _strip_audit_fields(obj: Any) -> Any:
    if isinstance(obj, dict):
        return {k: _strip_audit_fields(v) for k, v in obj.items() if k not in _AUDIT_FIELD_NAMES}
    if isinstance(obj, list):
        return [_strip_audit_fields(v) for v in obj]
    return obj


def _market_supply_summary(supply: Any) -> dict[str, Any] | None:
    if not isinstance(supply, dict) or supply.get("source") != "market":
        return None
    compact = {
        k: _strip_audit_fields(v)
        for k, v in supply.items()
        if k in _MARKET_SUPPLY_FIELDS and v is not None
    }
    return compact or None


def _capacity_fee_summary(offer: dict[str, Any]) -> dict[str, Any] | None:
    """M55 (QA Nexa 14.12): annual_kwh resolved the household capacity-fee band, but summary mode dropped it with `global`.
    Kept apart from fixed_total, which by contract excludes the capacity fee (opłata mocowa)."""
    g = offer.get("global") if isinstance(offer.get("global"), dict) else {}
    fees = g.get("national_fees") if isinstance(g.get("national_fees"), dict) else {}
    household = fees.get("capacity_fee_household") if isinstance(fees.get("capacity_fee_household"), dict) else None
    out: dict[str, Any] = {}
    if household:
        resolved = household.get("resolved")
        if resolved:
            out["household_pln_per_month"] = resolved.get("value_pln_per_month")
            out["household_band"] = resolved.get("band")
        elif household.get("bands"):
            out["household_pln_per_month"] = None
            out["household_note"] = "Pass annual_kwh to select the consumption band of the household capacity fee."
    if fees.get("capacity_fee_non_household_pln_per_kwh") is not None and not household:
        out["non_household_pln_per_kwh"] = fees["capacity_fee_non_household_pln_per_kwh"]
        out["non_household_note"] = "Charged only on consumption in the capacity-fee hours; see get_regulated_fees for the window."
    if not out:
        return None
    out["in_fixed_total"] = False
    return out


def _variants_summary(variants: Any) -> list[dict[str, Any]] | None:
    if not isinstance(variants, list) or not variants:
        return None
    out = []
    for v in variants:
        if not isinstance(v, dict):
            continue
        totals = {k: val for k, val in (v.get("summary") or {}).items()
                  if k in ("variable_total_pln_per_kwh", "fixed_total_pln_per_month", "power_total_pln_per_kw_month") and val is not None}
        condition = {"condition": v["condition"]} if v.get("condition") else {}  # FOOTNOTE variants: the printed condition
        out.append({"select": v.get("select"), **condition, **totals})
    return out or None


def format_price_response(payload: dict[str, Any], detail_level: str = "summary") -> dict[str, Any]:
    """Trim a /api/v1/prices JSON payload for the given detail level."""
    if detail_level == "detailed":
        return payload

    trimmed: dict[str, Any] = {}

    meta = payload.get("meta") or {}
    resolved = meta.get("resolved") or {}
    is_market_mode = bool(resolved.get("market")) or meta.get("mode") in {"market_pair", "market_only"}
    trimmed_meta = {
        "mode": meta.get("mode"),
        "date": meta.get("date"),
        "resolved": meta.get("resolved"),
        "last_updated_at": meta.get("last_updated_at") or meta.get("lastUpdatedAt"),
        # FX is a shared market fact (e.g. ENTSO-E EUR/MWh -> PLN/kWh via NBP),
        # not generic audit metadata. It stays omitted for ordinary tariff modes.
        "fx": _strip_audit_fields(meta.get("fx")) if is_market_mode and meta.get("fx") is not None else None,
        # Demo 30.11: the URE decision number + attribution notice is the "source per component" promise; keep it in summary.
        "attribution": meta.get("attribution") or None,
    }
    trimmed["meta"] = {k: v for k, v in trimmed_meta.items() if v is not None}

    offers = payload.get("offers") or []
    trimmed_offers = []
    for offer in offers:
        summary = offer.get("summary") or {}
        market_supply = _market_supply_summary(offer.get("supply"))
        dist = offer.get("distribution") if isinstance(offer.get("distribution"), dict) else {}
        tariff_supply = offer.get("supply") if isinstance(offer.get("supply"), dict) else {}
        trimmed_offer = {
            "tariff_code": offer.get("tariff_code"),
            # Demo 30.11: without the full id a model cannot call get_tariff_components; keep it in summary.
            "distribution_tariff_id": dist.get("tariff_id"),
            "supply_tariff_id": tariff_supply.get("tariff_id") if tariff_supply.get("source") != "market" else None,
            "variant": offer.get("variant"),
            "customer_variant": offer.get("customer_variant"),
            "effective_from": dist.get("effective_from"),
            "effective_to": dist.get("effective_to"),
            # F2-5 (QA 20.12): a tariff past its expected end (art. 47 ust. 2c, small OSDs on 2026 rates in 2027) must say so in summary
            "status": dist.get("status"),
            "expected_end": dist.get("expected_end"),
            "region": offer.get("region"),
            "zones": offer.get("zones"),
            # 18.12 (ENERGY TREND): the zone hours are the answer to "when is which rate" -- summary must not drop them.
            "zone_schedule": dist.get("zone_schedule"),
            # 23.12: statutory reliefs (2024-2025) lower the bill but are never in the totals -- the model must see them to say so.
            "reliefs": offer.get("reliefs") or None,
            "summary": _strip_audit_fields(summary),
            # F2-6/Q11 (Adam 21.12): which variant applies (PHASES=P3, NIGHT_BASELINE=...) and its totals, without going to detailed
            "variants": _variants_summary(offer.get("variants")),
            "capacity_fee": _capacity_fee_summary(offer),
            "supply": market_supply,
        }
        trimmed_offers.append({k: v for k, v in trimmed_offer.items() if v is not None})
    if trimmed_offers:
        trimmed["offers"] = trimmed_offers

    warnings = payload.get("warnings")
    trimmed["warnings"] = list(warnings) if warnings else []
    if payload.get("unmatched"):
        trimmed["unmatched"] = payload["unmatched"]

    return trimmed


def format_tariffs_markdown(tariffs: list[dict[str, Any]]) -> str:
    """Render a compact Markdown table for a list of tariff rows."""
    if not tariffs:
        return "_No tariffs found._"
    lines = ["| Code | Operator | Type | Zones | Region |", "|---|---|---|---|---|"]
    for t in tariffs:
        lines.append(
            "| {code} | {op} | {type} | {zones} | {region} |".format(
                code=t.get("tariff_code", "-"),
                op=t.get("operator_name", "-"),
                type=t.get("tariff_type", "-"),
                zones=t.get("zone_count", "-"),
                region=t.get("region", "-"),
            )
        )
    return "\n".join(lines)
