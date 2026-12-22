"""Market knowledge base for the Polish electricity market (§3.1 of the design spec).

This module is the embedded fallback schema: it works with zero network calls,
so the MCP server can boot instantly and answer discovery questions (operator
resolution, tariff search, the cheat-sheet resource) before — or even without —
ever reaching the live SENS API. `client.py` refreshes tariff/operator metadata
from the live API in the background and `resolve_operator`/`search_tariffs` fold
that data in when it is available, but never block the static fallback itself.
"""

from __future__ import annotations

import difflib
import re
import unicodedata
from dataclasses import dataclass
from typing import Literal

CustomerType = Literal["home", "small_business", "industry"]
ZonePreference = Literal["1-zone", "2-zone-night", "2-zone-peak", "2-zone-weekend", "3-zone"]


# ---------------------------------------------------------------------------
# Distribution System Operators (OSD)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Operator:
    osd: str
    default_retailer: str | None
    region: str
    aliases: tuple[str, ...]
    supported_tariff_groups: tuple[str, ...] = ("G", "C", "B", "A")
    # F2-2 (QA 20.12): city names match exactly only, never by typo distance (Lubin -> Lublin -> PGE, Inowrocław -> Wrocław -> TAURON)
    cities: tuple[str, ...] = ()


OPERATORS: tuple[Operator, ...] = (
    Operator(
        osd="PGE Dystrybucja S.A.",
        default_retailer="PGE Obrót S.A.",
        region="Mazowieckie / Łódzkie / Lubelskie / Podlaskie / Podkarpackie / Świętokrzyskie",
        aliases=("pge", "pge dystrybucja", "pge dystrybucja s.a.", "pge obrot", "pge obrót"),
        # voivodeship capitals served by this OSD (M53, 14.12: Łódź/Lublin were unresolvable)
        cities=("łódź", "lodz", "lublin", "białystok", "bialystok", "rzeszów", "rzeszow", "kielce"),
    ),
    Operator(
        osd="TAURON Dystrybucja S.A.",
        default_retailer="TAURON Sprzedaż Sp. z o.o.",
        region="Małopolskie / Śląskie / Opolskie / Dolnośląskie / Świętokrzyskie",
        aliases=("tauron", "tauron dystrybucja", "tauron sprzedaz", "tauron sprzedaż"),
        cities=("kraków", "krakow", "katowice", "wrocław", "wroclaw", "opole"),
    ),
    Operator(
        osd="Enea Operator Sp. z o.o.",
        default_retailer="Enea S.A.",
        region="Wielkopolskie / Zachodniopomorskie / Lubuskie / Kujawsko-Pomorskie",
        aliases=("enea", "enea operator"),
        cities=("poznan", "poznań", "szczecin", "bydgoszcz", "zielona góra", "zielona gora",
                "gorzów wielkopolski", "gorzow wielkopolski", "gorzów", "gorzow"),
    ),
    Operator(
        osd="Energa-Operator S.A.",
        default_retailer="ENERGA-OBRÓT S.A.",
        region="Pomorskie / Warmińsko-Mazurskie / Kujawsko-Pomorskie (część)",
        aliases=("energa", "energa-operator", "energa operator", "energa obrot", "energa obrót"),
        cities=("gdansk", "gdańsk", "toruń", "torun", "olsztyn"),
    ),
    Operator(
        osd="Stoen Operator Sp. z o.o.",
        default_retailer="E.ON Polska S.A.",  # M57: sprzedawca z urzędu in Warsaw; SENS serves its tariffs
        region="Warszawa (miasto) / Mazowieckie (tylko Warszawa)",  # F1-7: region='mazowieckie' must not reject Warszawa
        aliases=("stoen", "stoen operator"),
        cities=("warszawa", "warsaw"),
    ),
)


# ---------------------------------------------------------------------------
# Tariff groups
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TariffGroup:
    code: str
    name: str
    description: str
    zones: int
    customer_types: tuple[CustomerType, ...]
    zone_preference: ZonePreference | None = None


TARIFF_GROUPS: tuple[TariffGroup, ...] = (
    TariffGroup("G11", "Taryfa jednostrefowa", "Jedna stała stawka przez całą dobę.", 1, ("home",), "1-zone"),
    TariffGroup("G12", "Taryfa dzień/noc", "Niższa stawka w godzinach 22:00-06:00 oraz 13:00-15:00.", 2, ("home",), "2-zone-night"),
    TariffGroup("G12w", "Taryfa weekendowa", "Niższa stawka w nocy oraz w soboty, niedziele i dni wolne.", 2, ("home",), "2-zone-weekend"),
    TariffGroup("G13", "Taryfa trzystrefowa", "Trzy strefy czasowe: szczyt, poza szczytem, noc.", 3, ("home",), "3-zone"),
    TariffGroup("C11", "Taryfa jednostrefowa (biznes nN)", "Jedna stała stawka, niskie napięcie.", 1, ("small_business",), "1-zone"),
    TariffGroup("C12a", "Taryfa szczyt/poza szczytem", "Dwie strefy: szczyt przedpołudniowy/popołudniowy i reszta doby.", 2, ("small_business",), "2-zone-peak"),
    TariffGroup("C12b", "Taryfa dzień/noc (biznes nN)", "Dwie strefy: dzień i noc.", 2, ("small_business",), "2-zone-night"),
    TariffGroup("B21", "Taryfa SN podstawowa", "Średnie napięcie, jedna lub dwie strefy podstawowe.", 2, ("industry",)),
    TariffGroup("B22", "Taryfa SN rozszerzona", "Średnie napięcie, rozbudowany podział stref.", 2, ("industry",)),
    TariffGroup("B23", "Taryfa SN pełna", "Średnie napięcie, pełny podział stref czasowych.", 3, ("industry",), "3-zone"),
    TariffGroup("A21", "Taryfa WN podstawowa", "Wysokie napięcie, duzi odbiorcy przemysłowi.", 2, ("industry",)),
    TariffGroup("A23", "Taryfa WN pełna", "Wysokie napięcie, pełny podział stref czasowych.", 3, ("industry",), "3-zone"),
)


CHEAT_SHEET_MARKDOWN = """\
# SENS Energy Market Cheat Sheet

## Distribution Operators (OSD) vs Retailers (Sprzedawcy)
SENS separates the **network operator (OSD)** — who owns the wires and is a
regional monopoly — from the **retailer (sprzedawca)** — who sells you energy
and who you can freely choose. Always pass the exact OSD/sprzedawca string;
use `resolve_operator` to turn a city or a colloquial company name into the
exact values the API expects.

| OSD | Default retailer | Region |
|---|---|---|
| PGE Dystrybucja S.A. | PGE Obrót S.A. | Mazowieckie / Łódzkie / Lubelskie / Podlaskie / Podkarpackie / Świętokrzyskie |
| TAURON Dystrybucja S.A. | TAURON Sprzedaż Sp. z o.o. | Małopolskie / Śląskie / Opolskie / Dolnośląskie / Świętokrzyskie |
| Enea Operator Sp. z o.o. | Enea S.A. | Wielkopolskie / Zachodniopomorskie / Lubuskie / Kujawsko-Pomorskie |
| Energa-Operator S.A. | ENERGA-OBRÓT S.A. | Pomorskie / Warmińsko-Mazurskie / Kujawsko-Pomorskie (część) |
| Stoen Operator Sp. z o.o. | E.ON Polska S.A. | Warszawa (miasto) / Mazowieckie (tylko Warszawa) |

The table above is the embedded offline fallback. When the live SENS catalog is
reachable, `resolve_operator` also discovers additional OSD names from it.

## Tariff groups
The list below is the embedded offline fallback of common groups. `search_tariffs`
also folds in additional tariff codes discovered from the live SENS catalog when
metadata is available.

- **G (household):** G11 (1-zone flat), G12 (2-zone day/night), G12w (2-zone
  weekend), G13 (3-zone).
- **C (small/medium business, low voltage):** C11 (1-zone), C12a
  (peak/off-peak), C12b (day/night).
- **B (medium voltage industry):** B21, B22, B23.
- **A (high voltage large industry):** A21, A23.

## Price component structure
Every offer breaks down into: energy price (PLN/MWh), distribution
fixed/variable charges, and national fees (capacity/mocowa, RES/OZE,
cogeneration, transition, quality). Use `get_prices` for the full computed
breakdown — never re-derive totals client-side, the backend is the single
source of truth.

## Tools
- `resolve_operator(query, region=None)` — fuzzy-resolve a city or company
  name to the exact `dso`/`retailer` strings; when supplied, `region` is a
  constraint/disambiguator and conflicting matches are rejected.
- `search_tariffs(customer_type, zone_preference=None, operator=None)` —
  discover valid tariff codes for a customer profile.
- `get_prices(dso, tariff, ...)` — fetch composite prices and rate breakdown.
- `get_tariff_components(tariff_id)` — inspect a tariff's URE-approved rates.
- `get_regulated_fees(fee_type, date)` — nationwide fees: capacity (household bands), OZE, cogeneration, quality, quality_zonal (2027, PSE zones).
- `get_regulatory_indicators(indicator, date)` — URE indicators (average market price, risk-free rate, ...); an empty period says why in meta.note.
"""


# ---------------------------------------------------------------------------
# Fuzzy resolution
# ---------------------------------------------------------------------------


def _normalize(s: str) -> str:
    return s.strip().casefold()


_REGION_NOISE = {"part", "of", "area", "city", "czesc", "miasto"}


def _normalize_region_fragment(value: str) -> str:
    folded = unicodedata.normalize("NFKD", value.casefold())
    asciiish = "".join(ch for ch in folded if not unicodedata.combining(ch))
    tokens = re.findall(r"[a-z0-9]+", asciiish)
    return " ".join(token for token in tokens if token not in _REGION_NOISE)


def _region_matches(op: Operator, region: str | None) -> bool:
    """Match one explicit coverage segment, not arbitrary substrings.

    In particular, `Pomorskie` must not accidentally match the `pomorskie`
    suffix inside `Kujawsko-Pomorskie`. Slash-separated coverage entries are
    authoritative; presentation qualifiers such as `city`, `area`, and
    `part of` are ignored for matching.
    """
    if region is None or not region.strip():
        return True
    requested = _normalize_region_fragment(region)
    if not requested:
        return True
    if requested == _normalize_region_fragment(op.region):
        return True
    parts = [_normalize_region_fragment(part) for part in op.region.split("/")]
    return any(part == requested or part.startswith(requested + " ") for part in parts if part)


def _build_alias_index() -> dict[str, Operator]:
    idx: dict[str, Operator] = {}
    for op in OPERATORS:
        candidates = [op.osd, *op.aliases]
        if op.default_retailer is not None:
            candidates.append(op.default_retailer)
        for cand in candidates:
            idx[_normalize(cand)] = op
    return idx


_ALIAS_INDEX: dict[str, Operator] = _build_alias_index()


def _clean_live_osds(live_osds: list[str] | None) -> list[str]:
    return sorted(
        {
            value.strip()
            for value in (live_osds or [])
            if isinstance(value, str) and value.strip()
        },
        key=str.casefold,
    )


def _starts_word(q: str, name: str) -> bool:
    """QA 22.12 (Nexa): the query begins the name or a word of it. 'erg' in the middle of 'energa' sent ERG S.A. to Energa-Operator."""
    return re.search(rf"(?<![^\W_]){re.escape(q)}", name) is not None


def _live_name_match(q: str, name: str) -> bool:
    """F2-2 (QA 20.12): a query matches a live OSD name from its start (the company, 'polenergia', 'pkp energetyka'), not a town
    inside it: 'gdynia' picked 'Zarząd Morskiego Portu Gdynia' for a Gdynia household (Energa)."""
    n = _normalize(name)
    return n.startswith(q) or n in q


_LEGAL_FORM = {"sp", "z", "o", "oo", "spolka", "ograniczona", "ograniczonej", "odpowiedzialnoscia", "s", "a", "sa", "akcyjna", "spj", "jawna",
               "komandytowa", "k"}


def _tokens(s: str) -> list[str]:
    folded = unicodedata.normalize("NFKD", s.casefold().replace("ł", "l"))
    return re.findall(r"[a-z0-9]+", "".join(ch for ch in folded if not unicodedata.combining(ch)))


def _name_key(name: str) -> str:
    """The company name without its legal form: 'Plus Energia sp. z o.o.' == 'Plus Energia Spółka z ograniczoną odpowiedzialnością'."""
    return " ".join(t for t in _tokens(name) if t not in _LEGAL_FORM)


def _inside_name(query: str, name: str) -> bool:
    """The query is a run of words in the middle of the name -- a town ('Jelenia Góra' in 'ECO Jelenia Góra') or a generic phrase
    ('Azoty Zakłady'): no evidence for this company, and none for another one either."""
    phrase = " ".join(t for t in _tokens(query) if t not in _LEGAL_FORM)
    full = " ".join(t for t in _tokens(name) if t not in _LEGAL_FORM)
    return " " in phrase and f" {phrase} " in f" {full} " and not full.startswith(phrase)


def _words_match(query: str, name: str) -> bool:
    """QA 21.12 (Nexa): short forms people use for small OSDs -- 'Azoty Police', 'ZIE Klak'. Every query word must be a word of the name,
    a prefix (>= 5 letters) of one, or the initials of consecutive words ('zie' = Zakład Instalacji Elektroenergetycznych). Two words
    at least: a single word is usually a town ('Gdynia' must not pick the Gdynia port authority, F2-2)."""
    q = [t for t in _tokens(query) if t not in _LEGAL_FORM]
    w = [t for t in _tokens(name) if t not in _LEGAL_FORM]
    if len(q) < 2:
        return False
    initials = "".join(t[0] for t in w)

    def hit(t: str) -> bool:
        return t in w or (len(t) >= 5 and any(x.startswith(t) for x in w)) or (len(t) >= 2 and t.isalpha() and t in initials)
    return all(hit(t) for t in q)


def _live_osd_to_dict(osd: str) -> dict:
    """Return the common resolver shape without inventing unavailable metadata."""
    # M53: a live name that IS one of the embedded operators (typo -> live fuzzy match) keeps its known metadata
    embedded = _ALIAS_INDEX.get(_normalize(osd))
    if embedded is not None and _normalize(embedded.osd) == _normalize(osd):
        return _operator_to_dict(embedded)
    return {
        "dso": osd,
        "default_retailer": None,
        "region": None,
        "supported_tariff_groups": [],
    }


def _resolve_live_osd(query: str, live_osds: list[str] | None) -> dict | None:
    """Resolve against source-faithful OSD names discovered from /tariffs.

    Exact/substring matching is attempted first. A single strict fuzzy match is
    then allowed for harmless typography differences such as `Sp. z o.o.` versus
    source-faithful `Sp. z o. o.`. Multiple live matches are treated as
    ambiguous rather than guessed.
    """
    names = _clean_live_osds(live_osds)
    if not names:
        return None

    q = _normalize(query)
    key = _name_key(query)
    whole = {_name_key(name) for name in names if key and f"{_name_key(name)} ".startswith(f"{key} ")}
    if whole == {key}:  # 'ERG' is ERG S.A., not ERGO ENERGY; 'Grupa Azoty' or 'Green Lights' starts several companies and stays ambiguous
        return _live_osd_to_dict(next(name for name in names if _name_key(name) == key))
    direct = [name for name in names if _live_name_match(q, name)]
    if len({_name_key(name) for name in direct}) == 1:  # QA 21.12: 'sp. z o.o.' and 'Spółka z o.o.' spellings of one company
        return _live_osd_to_dict(direct[0])
    if len(direct) > 1:
        return None
    if any(_inside_name(query, name) for name in names):
        return None
    words = [name for name in names if _words_match(query, name)]
    if len({_name_key(name) for name in words}) == 1:
        return _live_osd_to_dict(words[0])
    if len(words) > 1:
        return None

    normalized_to_names: dict[str, list[str]] = {}
    for name in names:
        normalized_to_names.setdefault(_normalize(name), []).append(name)
    close = difflib.get_close_matches(q, normalized_to_names.keys(), n=5, cutoff=0.8)
    candidates = {
        name
        for normalized in close
        for name in normalized_to_names[normalized]
    }
    if len(candidates) == 1:
        return _live_osd_to_dict(next(iter(candidates)))
    return None


def resolve_operator(
    query: str,
    region: str | None = None,
    live_osds: list[str] | None = None,
    allow_fuzzy: bool = True,
) -> dict | None:
    """Resolve a natural-language name; an explicit region constrains the result.

    Curated exact/prefix-style matches are considered first. When live metadata
    is available, a direct live legal-entity match outranks typo-based embedded
    matching. `allow_fuzzy=False` exposes the high-confidence embedded fast path
    used by the MCP tool before deciding whether it needs a metadata refresh.
    """
    if not query or not query.strip():
        return None

    q = _normalize(query)
    matched_ops: list[Operator] = []
    seen_osds: set[str] = set()
    for op in OPERATORS:
        candidates = [op.osd, *op.aliases]
        if op.default_retailer is not None:
            candidates.append(op.default_retailer)
        if q in {_normalize(c) for c in op.cities}:
            candidates.append(q)  # a city matches only whole (F2-2)
        for cand in candidates:
            cand_n = _normalize(cand)
            # Query-as-prefix/substring is useful for short aliases (e.g. `ene`
            # deliberately matches Enea + Energa and becomes ambiguous). The
            # reverse direction is unsafe: `enea` must not prove that `eneax`
            # is the same legal entity.
            if _starts_word(q, cand_n):
                if op.osd not in seen_osds:
                    matched_ops.append(op)
                    seen_osds.add(op.osd)
                break

    if region is not None and region.strip():
        matched_ops = [op for op in matched_ops if _region_matches(op, region)]

    if len(matched_ops) == 1:
        return _operator_to_dict(matched_ops[0])
    if len(matched_ops) > 1:
        return None

    # A live catalog identity is stronger evidence than a typo-distance guess
    # against the five embedded fallbacks. Region-constrained live resolution is
    # intentionally not attempted because the catalog does not carry an
    # authoritative operator coverage map.
    if region is None or not region.strip():
        live_match = _resolve_live_osd(query, live_osds)
        if live_match is not None:
            return live_match

    if not allow_fuzzy:
        return None
    # QA 21.12: 'Zael Dystrybucja' / 'PAD RES Dystrybucja' typo-matched 'PGE Dystrybucja'; when the words name a catalog company, no guess
    if any(_inside_name(query, n) or _words_match(query, n) for n in _clean_live_osds(live_osds)):
        return None

    # Keep typo tolerance deliberately strict. At 0.6, a previously unknown
    # company such as POLENERGIA was incorrectly substituted with Energa/PGE.
    # 0.8 still covers intended transposition typos such as tauorn -> tauron
    # while preferring unresolved over returning another legal entity.
    matches = difflib.get_close_matches(
        q,
        _ALIAS_INDEX.keys(),
        n=5 if region is not None and region.strip() else 1,
        cutoff=0.8,
    )
    fuzzy_ops: list[Operator] = []
    fuzzy_seen: set[str] = set()
    for match in matches:
        op = _ALIAS_INDEX[match]
        if op.osd in fuzzy_seen:
            continue
        if not _region_matches(op, region):
            continue
        fuzzy_ops.append(op)
        fuzzy_seen.add(op.osd)

    if len(fuzzy_ops) == 1:
        return _operator_to_dict(fuzzy_ops[0])
    return None


def is_exact_name(query: str, dso: str) -> bool:
    """The query names this OSD (its name, an alias, its retailer or a part of the name) rather than a typo of it."""
    q = _normalize(query)
    names = [dso]
    for op in OPERATORS:
        if op.osd == dso:
            names += [*op.aliases, *op.cities, *([op.default_retailer] if op.default_retailer else [])]
    return any(_starts_word(q, _normalize(n)) for n in names)


def resolve_operator_candidates(
    query: str,
    n: int = 3,
    live_osds: list[str] | None = None,
) -> list[str]:
    """Return up to n close OSD matches for use in error-message suggestions."""
    if not query or not query.strip():
        return []
    q = _normalize(query)
    # QA 21.12: catalog names holding every query word come first ('Zael Dystrybucja' suggested PGE first; 'Azoty' suggested nothing)
    qw = [t for t in _tokens(query) if t not in _LEGAL_FORM]
    def holds(name: str) -> bool:
        # one word only among the first two words of the name: 'Azoty' (Grupa Azoty), not a town ('Wrocław', 'Gdynia') further in
        w = [t for t in _tokens(name) if t not in _LEGAL_FORM]
        w = w[:2] if len(qw) == 1 else w
        return bool(qw) and all(any(x == t or (len(t) >= 4 and x.startswith(t)) for x in w) for t in qw)
    seen: list[str] = [name for name in _clean_live_osds(live_osds) if holds(name)][:n]
    live_names = _clean_live_osds(live_osds)
    live_norm = {_normalize(name): name for name in live_names}
    direct_live = [name for name in live_names if _live_name_match(q, name)]
    # M53: 0.4 suggested Stoen for "Wrocław" and random OSDs for gibberish; 0.6 still pairs "ene" with Enea/Energa
    embedded = [_ALIAS_INDEX[m].osd for m in difflib.get_close_matches(q, _ALIAS_INDEX.keys(), n=n, cutoff=0.6)]
    fuzzy_live = [live_norm[v] for v in difflib.get_close_matches(q, live_norm.keys(), n=n, cutoff=0.6)]
    for osd in [*embedded, *direct_live, *fuzzy_live]:
        if osd not in seen:
            seen.append(osd)
    seen = [name for name in seen if not _inside_name(query, name)]  # 'Jelenia Góra' is a town, not 'ECO Jelenia Góra'
    return seen[:n]


def _operator_to_dict(op: Operator) -> dict:
    return {
        "dso": op.osd,
        "default_retailer": op.default_retailer,
        "region": op.region,
        "supported_tariff_groups": list(op.supported_tariff_groups),
    }


def _live_code_customer_type(code: str) -> CustomerType | None:
    """Infer only the broad voltage/customer family encoded in a tariff code.

    This intentionally does not invent zone counts or marketing names for live-only
    codes. Those details remain authoritative in the REST catalog.
    """
    normalized = code.strip().upper()
    if normalized.startswith("G"):
        return "home"
    if normalized.startswith(("C", "R")):  # F2-4: R = ryczałt (street lights, billboards, small unmetered loads), not industry
        return "small_business"
    if normalized.startswith(("A", "B")):
        return "industry"
    return None


def search_tariffs(
    customer_type: CustomerType,
    zone_preference: ZonePreference | None = None,
    operator: str | None = None,
    live_codes: list[str] | None = None,
    operator_codes: set[str] | None = None,
    code_zones: dict[str, int] | None = None,
    upcoming: dict[str, str] | None = None,
) -> list[dict]:
    """Filter the embedded catalog and optionally enrich it with live codes.

    `operator_codes` (M56): the codes the live catalog holds for the requested
    operator; when given, only those codes are returned.

    The embedded entries carry curated descriptions and zone metadata. Live-only
    codes are added only when no `zone_preference` is requested, because a bare
    code is not enough evidence to infer its exact zone schedule safely.
    """
    results = [g for g in TARIFF_GROUPS if customer_type in g.customer_types]
    if zone_preference is not None:
        results = [g for g in results if g.zone_preference == zone_preference]
    spelling: dict[str, str] = {}
    if operator_codes is not None:
        # F2-4 (QA 20.12): the operator's own spelling ('C11s', not another OSD's 'C11S'), so the code works in get_prices as returned
        spelling = {c.casefold(): c for c in sorted(operator_codes)}
        results = [g for g in results if g.code.casefold() in spelling]
        live_codes = [spelling[c.casefold()] for c in (live_codes or []) if c.casefold() in spelling] + sorted(operator_codes)
    # F2-4: live codes join a zone_preference only when the zone count decides it (1 or 3 zones); 2-zone kinds stay curated-only
    pref_zones = {"1-zone": 1, "3-zone": 3}.get(zone_preference or "")

    response = [
        {
            "code": spelling.get(g.code.casefold(), g.code),
            "name": g.name,
            "description": g.description,
            "zones": g.zones,
        }
        for g in results
    ]

    if (zone_preference is None or pref_zones) and live_codes:
        existing = {row["code"].casefold() for row in response}
        for code in sorted(set(live_codes), key=str.casefold):
            if _live_code_customer_type(code) != customer_type or code.casefold() in existing:
                continue
            if pref_zones and (code_zones or {}).get(code) != pref_zones:
                continue
            response.append(
                {
                    "code": code,
                    "name": f"Taryfa {code}",
                    "description": "Kod z katalogu taryf SENS (bez opisu w ściądze); stawki i strefy: get_prices / get_tariff_components.",
                    "zones": (code_zones or {}).get(code),
                }
            )
            existing.add(code.casefold())

    for row in response:  # F2-4: a code of the operator's next tariff only (2027 in December) says from when
        start = (upcoming or {}).get(row["code"])
        if start:
            row["available_from"] = start
    return response


def _brand_key(name: str) -> str:
    folded = unicodedata.normalize("NFKD", name.casefold()).replace("ł", "l")
    tokens = re.findall(r"[a-z]+", "".join(ch for ch in folded if not unicodedata.combining(ch)))
    return " ".join(tokens[:2])


def operator_codes(dso: str, codes_by_osd: dict[str, set[str]]) -> set[str] | None:
    """M56: tariff codes the live catalog holds for one OSD; None when the catalog does not know it.

    Exact name first; the big five also match by their first two words, because the catalog spells them as legal
    names ("Stoen Operator Spółka z ograniczoną odpowiedzialnością" vs "Stoen Operator Sp. z o.o.")."""
    exact = [codes for name, codes in codes_by_osd.items() if _normalize(name) == _normalize(dso)]
    if not exact and any(_normalize(op.osd) == _normalize(dso) for op in OPERATORS):
        key = _brand_key(dso)
        exact = [codes for name, codes in codes_by_osd.items() if _brand_key(name) == key]
    if not exact:
        return None
    return set().union(*exact)


def operator_upcoming(dso: str, upcoming_by_osd: dict[str, dict[str, str]]) -> dict[str, str] | None:
    """F2-4: {code: first start} of the operator's codes not in force today, matched like operator_codes."""
    found = operator_codes(dso, {osd: set(codes) for osd, codes in upcoming_by_osd.items()})
    if not found:
        return None
    merged: dict[str, str] = {}
    for osd, codes in upcoming_by_osd.items():
        for code, start in codes.items():
            if code in found:
                merged[code] = min(merged.get(code, start), start)
    return merged


def known_tariff_codes() -> list[str]:
    return [g.code for g in TARIFF_GROUPS]
