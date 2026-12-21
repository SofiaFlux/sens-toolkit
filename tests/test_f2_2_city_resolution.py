"""F2-2/F1-7 (QA weekend 20.12): towns outside the voivodeship capitals silently resolved to a wrong OSD."""
from sens_mcp import discovery

LIVE = ["Zarząd Morskiego Portu Gdynia S.A.", "Polenergia Dystrybucja Sp. z o.o.", "PKP Energetyka S.A."]


def dso(query, region=None):
    r = discovery.resolve_operator(query, region=region, live_osds=LIVE)
    return r and r["dso"]


def test_towns_are_not_typo_matched_to_a_capital():
    assert dso("Lubin") is None          # was PGE (Lublin)
    assert dso("Inowrocław") is None     # was TAURON (Wrocław)
    assert discovery.resolve_operator_candidates("Inowrocław") == []


def test_town_inside_a_small_osd_name_is_not_that_osd():
    assert dso("Gdynia") is None         # was Zarząd Morskiego Portu Gdynia
    assert dso("polenergia") == "Polenergia Dystrybucja Sp. z o.o."
    assert dso("PKP Energetyka") == "PKP Energetyka S.A."


def test_capitals_and_company_typos_still_resolve():
    assert dso("Kraków") == "TAURON Dystrybucja S.A."
    assert dso("lodz") == "PGE Dystrybucja S.A."
    assert dso("tauorn") == "TAURON Dystrybucja S.A."
    assert discovery.is_exact_name("Gdańsk", "Energa-Operator S.A.")


def test_region_mazowieckie_keeps_warszawa():
    assert dso("Warszawa", region="mazowieckie") == "Stoen Operator Sp. z o.o."
    assert dso("Warszawa", region="Warszawa") == "Stoen Operator Sp. z o.o."
    assert dso("Bydgoszcz", region="pomorskie") is None  # Enea: Kujawsko-Pomorskie is not Pomorskie


import asyncio
from sens_mcp import server


def test_dropped_characters_are_said():
    """F3-6 (QA 20.12): emoji / control characters are reported, not silently dropped."""
    out = asyncio.run(server.resolve_operator("Kraków\U0001F600\u200b"))
    assert out["dso"] == "TAURON Dystrybucja S.A." and out["ignored_characters"] == ["\U0001F600", "\u200b"]
