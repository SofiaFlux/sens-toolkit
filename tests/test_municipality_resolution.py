"""F2-2 step 2 (22.12): a town resolves by its municipality through GET /api/v1/electricity/distributors."""
import asyncio

import pytest

from sens_mcp import server

ENEA = "ENEA Operator Sp. z o.o."


def row(name, voivodeship, *dsos, county="x", basis="listed_in_tariff", possible=()):
    return {"teryt": "1", "municipality": name, "kind": "urban", "county": county, "voivodeship": voivodeship,
            "distributors": [{"name": d, "area": None, "basis": basis} for d in dsos], "possible_additional": list(possible)}


VILLAGES = row("Wielka Nieszawka", "kujawsko-pomorskie", "ENERGA-OPERATOR S.A.")
VILLAGES["distributors"].append({"name": ENEA, "area": None, "basis": "listed_in_grid_code", "localities": ["Cierpice"]})

ROWS = {
    "Inowrocław": [row("Inowrocław", "kujawsko-pomorskie", ENEA, basis="by_elimination")],
    "Węgorzewo": [row("Węgorzewo", "warmińsko-mazurskie", "PGE Dystrybucja S.A.", "ENERGA-OPERATOR S.A.")],
    "Osiek": [row("Osiek", "małopolskie", "TAURON Dystrybucja S.A."), row("Osiek", "pomorskie", "ENERGA-OPERATOR S.A.", possible=[ENEA])],
    "87-134": [row("Zławieś Wielka", "kujawsko-pomorskie", "ENERGA-OPERATOR S.A."), row("Łubianka", "kujawsko-pomorskie", "ENERGA-OPERATOR S.A.")],
    "Wielka Nieszawka": [VILLAGES], "Cierpice": [VILLAGES], "87-165": [VILLAGES],
    "Skomlin": [row("Skomlin", "łódzkie")],
}


@pytest.fixture
def ask(monkeypatch):
    class Client:
        known_osd_names = [ENEA, "PGE Dystrybucja S.A.", "ENERGA-OPERATOR S.A.", "TAURON Dystrybucja S.A."]
        broken = False

        async def ensure_metadata(self):
            pass

        async def get_distributors(self, municipality):
            if self.broken:
                raise RuntimeError("down")
            return {"data": ROWS.get(municipality, []), "meta": {"matched_by": "postal_code" if municipality[:1].isdigit() else "municipality", "note": "n"}}

    client = Client()
    monkeypatch.setattr(server, "get_client", lambda: client)
    call = lambda q, region=None: asyncio.run(server.resolve_operator(q, region))
    call.client = client
    return call


def test_one_distributor(ask):
    out = ask("Inowrocław")
    assert (out["status"], out["dso"].upper(), out["match"], out["basis"]) == ("ok", ENEA.upper(), "municipality", "by_elimination")


def test_divided_or_repeated_name_is_never_picked(ask):
    assert ask("Węgorzewo")["error_code"] == "AMBIGUOUS_LOCATION"
    out = ask("Osiek")
    assert [m["dsos"] for m in out["suggestions"]["municipalities"]] == [["TAURON Dystrybucja S.A."], [ENEA, "ENERGA-OPERATOR S.A."]]


def test_region_narrows(ask):
    assert ask("Osiek", "małopolskie")["dso"] == "TAURON Dystrybucja S.A."
    out = ask("Osiek", "pomorskie")
    assert out["possible_additional"] == [ENEA]


def test_unknown_place_or_failed_lookup_behaves_as_before(ask):
    assert ask("Skomlin")["status"] == "error"
    ask.client.broken = True
    assert ask("Inowrocław")["error_code"] == "UNRESOLVABLE_OPERATOR"
    assert ask("tauorn")["dso"] == "TAURON Dystrybucja S.A."


def test_postal_code_with_one_distributor(ask):
    out = ask("87-134")
    assert out["dso"].upper() == "ENERGA-OPERATOR S.A." and out["match"] == "postal_code"
    assert out["municipality"] == "Zławieś Wielka, Łubianka"


def test_distributor_of_single_villages(ask):
    out = ask("Wielka Nieszawka")
    assert (out["dso"].upper(), out["possible_additional"]) == ("ENERGA-OPERATOR S.A.", [ENEA])
    assert ask("Cierpice")["error_code"] == ask("87-165")["error_code"] == "AMBIGUOUS_LOCATION"
