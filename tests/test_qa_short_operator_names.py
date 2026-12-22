from sens_mcp import discovery

LIVE = [
    'Grupa Azoty Zakłady Chemiczne "POLICE" S.A.',
    'Grupa Azoty Zakłady Azotowe "PUŁAWY" Spółka Akcyjna',
    "Zakład Instalacji Elektroenergetycznych Leszek Klak",
    "Zarząd Morskiego Portu Gdynia S.A.",
    "Plus Energia sp. z o.o.",
    "Plus Energia Spółka z ograniczoną odpowiedzialnością",
    "Energa-Operator S.A.",
]


def dso(q):
    r = discovery.resolve_operator(q, live_osds=LIVE)
    return r and r["dso"]


def test_short_forms_resolve_to_the_one_company():
    assert dso("Azoty Police") == 'Grupa Azoty Zakłady Chemiczne "POLICE" S.A.'
    assert dso("ZIE Klak") == "Zakład Instalacji Elektroenergetycznych Leszek Klak"
    assert dso("Plus Energia").startswith("Plus Energia")


def test_single_words_and_shared_words_stay_unresolved():
    assert dso("Gdynia") is None          # a town, F2-2
    assert dso("Grupa Azoty") is None     # two companies
    assert dso("Azoty Kraków") is None    # a word the name lacks


def test_a_town_inside_a_company_name_is_not_that_company():
    live = LIVE + ["ECO Jelenia Góra Sp. z o.o."]
    assert discovery.resolve_operator("Jelenia Góra", live_osds=live) is None


def test_a_generic_phrase_inside_some_names_resolves_nowhere():
    live = LIVE + ['Grupa Azoty Kopalnie i Zakłady Chemiczne Siarki "Siarkopol" S.A.', "Grupa Azoty Zakłady Azotowe Chorzów S.A."]
    assert discovery.resolve_operator("Azoty Zakłady", live_osds=live) is None


def test_words_of_a_smaller_catalog_osd_never_typo_match_a_big_one():
    live = LIVE + ['"Zael-Dystrybucja 1" sp. z o.o.', "ZAEL-DYSTRYBUCJA 2 Sp. z o.o.", "PGE Dystrybucja S.A.", "ORLEN Energomedia Operator sp. z o.o."]
    assert discovery.resolve_operator("Zael Dystrybucja", live_osds=live) is None
    assert discovery.resolve_operator("Energomedia Operator", live_osds=live) is None
    assert discovery.resolve_operator("PGE Dystrybucja", live_osds=live)["dso"] == "PGE Dystrybucja S.A."
    assert discovery.resolve_operator("tauorn", live_osds=live)["dso"].startswith("TAURON")  # typo tolerance kept


def test_suggestions_put_catalog_names_with_the_query_words_first():
    live = LIVE + ["ZAEL-DYSTRYBUCJA 2 Sp. z o.o.", "PGE Dystrybucja S.A."]
    assert discovery.resolve_operator_candidates("Zael Dystrybucja", live_osds=live)[0] == "ZAEL-DYSTRYBUCJA 2 Sp. z o.o."
    assert discovery.resolve_operator_candidates("Azoty", live_osds=live)[:2] == [n for n in sorted(live, key=str.casefold) if "Azoty" in n][:2]


def test_a_town_gets_no_company_suggestion():
    assert discovery.resolve_operator_candidates("Gdynia", live_osds=LIVE) == []
    assert discovery.resolve_operator_candidates("Jelenia Góra", live_osds=LIVE + ["ECO Jelenia Góra Sp. z o.o."]) == []


def test_a_company_name_inside_a_big_five_name_is_not_that_operator():
    """QA 22.12: 'ERG' -> Energa-Operator, match=exact; ERG S.A. is an operator of its own."""
    live = ["ERG S.A.", "ERGO ENERGY Sp. z o.o.", "Energa-Operator S.A."]
    assert discovery.resolve_operator("ERG", allow_fuzzy=False) is None
    assert discovery.resolve_operator("ERG", live_osds=live)["dso"] == "ERG S.A."
    assert discovery.is_exact_name("ERG", "ERG S.A.") and not discovery.is_exact_name("ERG", "Energa-Operator S.A.")
    assert discovery.resolve_operator("energa")["dso"] == "Energa-Operator S.A."
    assert discovery.resolve_operator("ene", live_osds=live) is None  # still ambiguous: Enea + Energa
    group = ["Green Lights Sp. z o.o.", "Green Lights Holding Sp. z o.o."]
    assert discovery.resolve_operator("Green Lights", live_osds=group) is None
