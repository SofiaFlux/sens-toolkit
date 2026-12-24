"""Async HTTP client for the SENS Energy Data API.

Implements the non-blocking lazy initialization strategy from design spec
§5: the server boots instantly using the embedded fallback schema in
`discovery.py`, and this client refreshes live tariff/operator metadata in the
background on the first real tool call rather than blocking startup.

Also centralizes structured-error mapping for real HTTP failures
(401/403/timeout/5xx) so raw httpx exceptions never reach the MCP client.
"""

from __future__ import annotations

import asyncio
import datetime
import re
from collections import Counter
import contextlib
import os
import time
from typing import Any

import httpx

DEFAULT_BASE_URL = "https://api.getsens.energy"

# The API limits each key per calendar minute and counts every attempt (429s too), so a fast retry only burns the
# next window. Wait for the next minute (or Retry-After when the API sends one), at most this many times.
RATE_LIMIT_RETRIES = 2
RATE_LIMIT_MAX_WAIT_S = 65.0


def _rate_limit_wait(resp: httpx.Response) -> float:
    retry_after = resp.headers.get("Retry-After", "")
    if retry_after.strip().isdigit():
        return min(float(retry_after), RATE_LIMIT_MAX_WAIT_S)
    return 60.5 - time.time() % 60  # next calendar-minute window + a margin for clock skew


CATALOG_MAX_PAGES = 20  # ponytail: 20k rows ceiling; the catalog had 6901 on 14.12
PYPI_JSON_URL = "https://pypi.org/pypi/sens-mcp/json"

class SensApiError(Exception):
    """Raised for any SENS API failure; carries a structured error payload."""

    def __init__(self, error_code: str, message: str, remediation: str | None = None):
        # F3-3/F1-17 (QA 20.12): a 5000-char query came back as Tomcat's raw HTML error page and was echoed whole; plain text, capped
        if re.search(r"<\s*(html|!doctype|body|h1)\b", message, re.I):
            message = " ".join(re.sub(r"<[^>]+>", " ", re.sub(r"(?is)<(style|script)[^>]*>.*?</\1>", " ", message)).split())
        if len(message) > 400:
            message = message[:400] + "... (truncated)"
        super().__init__(message)
        self.error_code = error_code
        self.message = message
        self.remediation = remediation

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {
            "status": "error",
            "error_code": self.error_code,
            "message": self.message,
        }
        if self.remediation:
            d["remediation"] = self.remediation
        return d


# the decision names the seller, but the network belongs to its operator company, which is what /prices knows (QA Nexa 24.12)
# ponytail: one case; drop it when /tariffs returns the operator itself
_DSO_SPUN_OFF = {"PGE Energetyka Kolejowa S.A.": "PGE Energetyka Kolejowa Operator Spółka z ograniczoną odpowiedzialnością"}


class SensClient:
    """Thin async wrapper around httpx with background metadata caching."""

    def __init__(self, base_url: str | None = None, api_key: str | None = None, timeout: float = 15.0):
        self.base_url = base_url or os.environ.get("SENS_BASE_URL", DEFAULT_BASE_URL)
        self.api_key = api_key if api_key is not None else os.environ.get("SENS_API_KEY")
        self.timeout = timeout

        self._client: httpx.AsyncClient | None = None
        self._metadata_task: asyncio.Task | None = None
        self._known_tariff_codes: list[str] | None = None
        self._known_osd_names: list[str] | None = None
        self._codes_by_osd: dict[str, set[str]] = {}
        self._zones_by_code: dict[str, int] = {}
        self._metadata_lock = asyncio.Lock()
        self._version_task: asyncio.Task | None = None
        self.latest_version: str | None = None

    def _headers(self) -> dict[str, str]:
        headers = {"Accept": "application/json", "X-Client-Type": "mcp"}
        if self.api_key:
            headers["X-API-KEY"] = self.api_key
        return headers

    def _ensure_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(base_url=self.base_url, timeout=self.timeout)
        return self._client

    async def aclose(self) -> None:
        if self._metadata_task is not None and not self._metadata_task.done():
            self._metadata_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._metadata_task
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    def start_background_refresh(self) -> None:
        """Kick off a non-blocking background metadata refresh.

        Safe to call from a sync context (e.g. server startup) as long as an
        event loop is already running; it schedules a task and returns
        immediately without awaiting it.
        """
        if self._metadata_task is None or self._metadata_task.done():
            try:
                loop = asyncio.get_running_loop()
                self._metadata_task = loop.create_task(self._refresh_metadata())
                if self._version_task is None and not os.environ.get("SENS_MCP_NO_UPDATE_CHECK"):
                    self._version_task = loop.create_task(self._check_latest_version())
            except RuntimeError:
                # No running loop (e.g. import-time call outside async context);
                # metadata will lazily refresh on first real tool call instead.
                pass

    async def ensure_metadata(self) -> None:
        """Ensure a metadata refresh has been attempted at least once, without blocking startup.

        Called lazily on the first real tool invocation per design spec §5.
        """
        if self._known_tariff_codes is not None:
            return
        async with self._metadata_lock:
            if self._known_tariff_codes is not None:
                return
            if self._metadata_task is not None and not self._metadata_task.done():
                # A background refresh (start_background_refresh) is already
                # in flight — await it instead of firing a duplicate request.
                with contextlib.suppress(Exception):
                    await self._metadata_task
                return
            await self._refresh_metadata()

    async def _refresh_metadata(self) -> None:
        try:
            # M56 (14.12): the catalog holds ~6900 rows sorted by update time; page 0 alone missed most operators
            items: list = []
            for page in range(CATALOG_MAX_PAGES):
                data = await self._request("GET", "/api/v1/tariffs", params={"size": 1000, "page": page})
                # The public SENS collection envelope is `data`; keep the older
                # `items`/`content` aliases for compatibility with pre-release and
                # mocked responses instead of silently treating live metadata as empty.
                rows = data.get("data") or data.get("items") or data.get("content") or []
                items.extend(rows)
                total = data.get("total")
                if len(rows) < 1000 or not isinstance(total, int) or len(items) >= total:
                    break
            for row in items:
                if isinstance(row, dict) and row.get("operator_type") == "OSD" and isinstance(row.get("operator_name"), str):
                    row["operator_name"] = _DSO_SPUN_OFF.get(" ".join(row["operator_name"].split()), row["operator_name"])
            codes = sorted({row.get("tariff_code") for row in items if isinstance(row, dict) and row.get("tariff_code")})
            osd_names = sorted(
                {
                    row.get("operator_name").strip()
                    for row in items
                    if isinstance(row, dict)
                    and isinstance(row.get("operator_name"), str)
                    and row.get("operator_name").strip()
                    and str(row.get("operator_type", "")).upper() == "OSD"
                },
                key=str.casefold,
            )
            # zone count per code (majority vote over the catalog rows)
            zone_votes: dict[str, Counter] = {}
            for row in items:
                if not isinstance(row, dict) or not row.get("tariff_code"):
                    continue
                if isinstance(row.get("zone_count"), int):
                    zone_votes.setdefault(row["tariff_code"], Counter())[row["zone_count"]] += 1
            # F2-4 (QA 20.12): the newest tariff year gave 2027 codes in December (G12Aktywna, G12f: not in force yet) and hid the 2026 ones
            # still in force. Now: the newest year among tariffs that have started (a 2026 tariff past its end still applies, art. 47 ust. 2c)
            # + codes of tariffs that start later, with their first start.
            today = datetime.date.today().isoformat()
            started_years: dict[str, dict[int, set[str]]] = {}
            upcoming: dict[str, dict[str, str]] = {}
            for row in items:
                if not isinstance(row, dict) or not row.get("tariff_code") or str(row.get("operator_type", "")).upper() != "OSD" \
                        or not isinstance(row.get("operator_name"), str):
                    continue
                osd, code = row["operator_name"].strip(), row["tariff_code"]
                start = row.get("effective_from") or row.get("earliest_possible_effective_date")
                if start and str(start) > today:
                    prev = upcoming.setdefault(osd, {}).get(code)
                    upcoming[osd][code] = min(prev, str(start)) if prev else str(start)
                    continue
                year = re.search(r"_(\d{4})$", str(row.get("tariff_id") or ""))
                if year:
                    started_years.setdefault(osd, {}).setdefault(int(year.group(1)), set()).add(code)
            current = {osd: years[max(years)] for osd, years in started_years.items()}
            self._codes_by_osd = {osd: current.get(osd, set()) | set(upcoming.get(osd, {})) for osd in set(current) | set(upcoming)}
            self._upcoming_by_osd = {osd: {c: d for c, d in codes.items() if c not in current.get(osd, set())} for osd, codes in upcoming.items()}
            self._zones_by_code = {code: votes.most_common(1)[0][0] for code, votes in zone_votes.items()}
            self._known_tariff_codes = codes
            self._known_osd_names = osd_names
        except Exception:  # noqa: BLE001, S110 - deliberately broad and silent, see comment below
            # Background refresh failures must never surface as a hard error —
            # discovery.py's embedded fallback schema keeps working either way.
            # Leave metadata as None so a later call can retry rather than
            # permanently caching the failure as "loaded empty".
            pass

    async def _check_latest_version(self) -> None:
        """M59: newest sens-mcp on PyPI, once per process; any failure (offline, PyPI down) is silent."""
        try:
            async with httpx.AsyncClient(timeout=3.0) as pypi:
                resp = await pypi.get(PYPI_JSON_URL)
            if resp.status_code == 200:
                self.latest_version = resp.json()["info"]["version"]
        except Exception:  # noqa: BLE001, S110 - an update hint must never break the server
            pass

    @property
    def known_tariff_codes(self) -> list[str]:
        return self._known_tariff_codes or []

    @property
    def codes_by_osd(self) -> dict[str, set[str]]:
        return self._codes_by_osd

    @property
    def upcoming_by_osd(self) -> dict[str, dict[str, str]]:
        """{osd: {code: first start}} for codes not in force today (F2-4)."""
        return getattr(self, "_upcoming_by_osd", {})

    @property
    def zones_by_code(self) -> dict[str, int]:
        return self._zones_by_code

    @property
    def known_osd_names(self) -> list[str]:
        return self._known_osd_names or []

    async def _request(self, method: str, path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        client = self._ensure_client()
        clean_params = {k: v for k, v in (params or {}).items() if v is not None}
        waited = 0.0
        for attempt in range(RATE_LIMIT_RETRIES + 1):
            resp = await self._send(client, method, path, clean_params)
            if resp.status_code != 429 or attempt == RATE_LIMIT_RETRIES:
                break
            wait = _rate_limit_wait(resp)
            if waited + wait > RATE_LIMIT_MAX_WAIT_S:
                break
            await asyncio.sleep(wait)
            waited += wait
        return self._parse(resp, path, waited)

    async def _send(self, client: httpx.AsyncClient, method: str, path: str, params: dict[str, Any]) -> httpx.Response:
        try:
            return await client.request(method, path, params=params, headers=self._headers())
        except httpx.TimeoutException as e:
            raise SensApiError(
                "UPSTREAM_TIMEOUT",
                f"The SENS API did not respond in time: {e}",
                remediation="Retry the request; if it persists, check https://api.getsens.energy status.",
            ) from e
        except httpx.RequestError as e:
            raise SensApiError(
                "UPSTREAM_UNREACHABLE",
                f"Could not reach the SENS API: {e}",
                remediation="Check network connectivity and the SENS_BASE_URL environment variable.",
            ) from e

    def _parse(self, resp: httpx.Response, path: str, waited: float) -> dict[str, Any]:
        if resp.status_code in (401, 403):
            raise SensApiError(
                "UNAUTHORIZED",
                "Missing or invalid SENS API key.",
                remediation="Set the SENS_API_KEY environment variable for this MCP server (the env block of the server entry in your MCP client's configuration) and restart the client.",
            )
        if resp.status_code == 404:
            # QA W3-004: pass the API's own reason (e.g. operator_not_found) instead of "resource not found: /api/v1/prices"
            try:
                body = resp.json()
            except ValueError:
                body = {}
            body = body if isinstance(body, dict) else {}
            reasons = [w.get("message") for w in body.get("warnings") or [] if isinstance(w, dict) and w.get("message")]
            reason = body.get("message") or body.get("detail") or "; ".join(reasons)
            raise SensApiError(
                "NOT_FOUND",
                reason or f"The requested resource was not found: {path}",
                remediation="Check the operator name with resolve_operator and the tariff code, or the tariff_id, and retry.",
            )
        if resp.status_code == 429:
            raise SensApiError(
                "RATE_LIMITED",
                f"The SENS API per-minute limit for this key is still exceeded after waiting {waited:.0f} s.",
                remediation=(
                    f"Retry this exact call in about {_rate_limit_wait(resp):.0f} s; do not tell the user the data is "
                    "unavailable. Avoid parallel calls."
                ),
            )
        if resp.status_code >= 500:
            raise SensApiError(
                "UPSTREAM_ERROR",
                f"The SENS API returned a server error (HTTP {resp.status_code}).",
                remediation="This is likely transient; retry shortly.",
            )
        if resp.status_code >= 400:
            # M54: pass the API's own reason, not its JSON body re-encoded inside message
            try:
                body = resp.json()
            except ValueError:
                body = None
            reason = None
            if isinstance(body, dict):
                reason = body.get("message") or body.get("detail") or body.get("error")
                details = [w.get("message") for w in body.get("warnings") or body.get("errors") or [] if isinstance(w, dict) and w.get("message")]
                if details:
                    reason = "; ".join([reason, *details] if reason else details)
            raise SensApiError(
                "BAD_REQUEST",
                f"The SENS API rejected the request (HTTP {resp.status_code}): {reason or resp.text[:500]}",
                remediation="Check the parameter values (dso, tariff, retailer, etc.) against sens://market/cheat-sheet.",
            )

        if resp.status_code == 304 or not resp.content:
            return {}
        try:
            return resp.json()
        except ValueError as e:
            raise SensApiError(
                "INVALID_RESPONSE",
                f"The SENS API returned a non-JSON response: {e}",
            ) from e

    async def get_prices(
        self,
        dso: str | None = None,
        retailer: str | None = None,
        tariff: str | None = None,
        market: str | None = None,
        date: str | None = None,
        annual_kwh: int | None = None,
        region: str | None = None,
        since: str | None = None,
        page: int = 0,
        size: int = 100,
        prosumer: bool | None = None,
        referred_group: str | None = None,
    ) -> dict[str, Any]:
        await self.ensure_metadata()
        return await self._request(
            "GET",
            "/api/v1/prices",
            params={
                "dso": dso,
                "retailer": retailer,
                "tariff": tariff,
                "market": market,
                "date": date,
                "annual_kwh": annual_kwh,
                "region": region,
                "since": since,
                "prosumer": None if prosumer is None else str(prosumer).lower(),
                "referred_group": referred_group,
                "page": page,
                "size": size,
            },
        )

    async def get_tariffs(
        self,
        since: str | None = None,
        page: int = 0,
        size: int = 100,
    ) -> dict[str, Any]:
        return await self._request(
            "GET",
            "/api/v1/tariffs",
            params={"since": since, "page": page, "size": size},
        )

    async def tariff_exists(self, tariff_id: str) -> bool:
        """Return whether a tariff id is present in the public catalog.

        The components endpoint is a collection filter and legitimately returns
        an empty list both for an unknown tariff id and for a known tariff with
        no component rows. Only the rare empty-components path needs this
        catalog walk; normal component lookups incur no extra request.
        """
        page = 0
        page_size = 1000
        while True:
            payload = await self.get_tariffs(page=page, size=page_size)
            rows = payload.get("data") or payload.get("items") or payload.get("content") or []
            if not isinstance(rows, list):
                raise SensApiError(
                    "INVALID_RESPONSE",
                    "The SENS tariff catalog returned a non-list collection.",
                    remediation="Retry the request; if it persists, report a backend schema mismatch.",
                )
            if any(isinstance(row, dict) and row.get("tariff_id") == tariff_id for row in rows):
                return True

            total = payload.get("total")
            if isinstance(total, (int, float)) and not isinstance(total, bool):
                if (page + 1) * page_size >= int(total):
                    return False
            elif len(rows) < page_size:
                return False

            # A full page with no trustworthy total means another page may
            # exist. Bound the walk so a malformed upstream envelope cannot
            # create an infinite MCP call.
            page += 1
            if page >= 10_000:
                raise SensApiError(
                    "INVALID_RESPONSE",
                    "The SENS tariff catalog pagination did not terminate.",
                    remediation="Retry the request; if it persists, report the catalog pagination issue.",
                )

    async def get_regulated_fees(
        self,
        fee_type: str | None = None,
        customer_scope: str | None = None,
        date: str | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
    ) -> dict[str, Any]:
        params = {"type": fee_type, "customer_scope": customer_scope, "date": date, "from": date_from, "to": date_to}
        return await self._request("GET", "/api/v1/electricity/regulated-fees", params={k: v for k, v in params.items() if v})

    async def get_regulatory_indicators(
        self,
        indicator: str | None = None,
        tariff_group: str | None = None,
        date: str | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
    ) -> dict[str, Any]:
        params = {"indicator": indicator, "tariff_group": tariff_group, "date": date, "from": date_from, "to": date_to}
        return await self._request("GET", "/api/v1/electricity/regulatory-indicators", params={k: v for k, v in params.items() if v})

    async def get_distributors(self, place: str) -> dict[str, Any]:
        """Distributors serving a municipality (gmina), town, village or postal code."""
        key = "postal_code" if re.fullmatch(r"\d\d-?\d{3}", place, re.ASCII) else "municipality"
        return await self._request("GET", "/api/v1/electricity/distributors", params={key: place})

    async def get_tariff_components(self, tariff_id: str, since: str | None = None, date: str | None = None) -> dict[str, Any]:
        return await self._request(
            "GET",
            "/api/v1/tariffs/components",
            params={"tariff_id": tariff_id, "since": since, **({"date": date} if date else {})},
        )
