"""
Tests for the prefix-match guards in the scrapers' drug resolver (no network, no DB).

Run from the repo root:
    python3 -m unittest backend.utils.test_drug_resolution -v
"""
import unittest
from unittest.mock import MagicMock

from backend.scrapers.base_scraper import BaseScraper
from backend.utils.drug_resolution import prefix_first_word, prefix_match_allowed


class PrefixFirstWord(unittest.TestCase):
    def test_salt_forms_still_prefix_match(self):
        self.assertEqual(prefix_first_word("amoxicillin trihydrate"), "amoxicillin")
        self.assertEqual(prefix_first_word("amoxicillin; clavulanate potassium"), "amoxicillin")

    def test_short_first_word_never_prefix_matches(self):
        self.assertIsNone(prefix_first_word("bcg vaccine"))

    def test_generic_vaccine_words_never_prefix_match(self):
        for name in [
            "vaccino haemophilus influenzae b coniugato",   # IT
            "vaccin gripal inactivat",                       # RO
            "vaccinum hepatitidis a inactivatum adsorbatum", # LV / Ph. Eur.
            "vacuna antihepatitis b",                        # PE
            "vacina viva contra o rotavírus",                # PT
            "virus contra la rabia (cepa wistar)",           # CO
            "virus della parotite ceppo jeryl lynn",         # IT
            "toxoide difterico 30 ui",                       # CO
            "vaccine, influenza",                            # punctuation stripped
            "cjepivo protiv bjesnoće",                       # HR
        ]:
            with self.subTest(name=name):
                self.assertIsNone(prefix_first_word(name))


class PrefixMatchAllowed(unittest.TestCase):
    def test_non_vaccine_query_on_untyped_row_unchanged(self):
        self.assertTrue(prefix_match_allowed("amoxicillin trihydrate", {"id": "a", "vaccine_type": None}))
        self.assertTrue(prefix_match_allowed("amoxicillin trihydrate", {"id": "a", "vaccine_type": "not-a-vaccine"}))
        self.assertTrue(prefix_match_allowed("amoxicillin trihydrate", {"id": "a"}))

    def test_non_vaccine_query_never_lands_on_a_vaccine(self):
        # tetanus immunoglobulin is not a vaccine — must not join the toxoid row
        self.assertFalse(prefix_match_allowed("tetanus immunoglobulin", {"id": "t", "vaccine_type": "tetanus"}))

    def test_brand_prefix_across_vaccine_types_refused(self):
        # Boostrix Polio (DTaP-IPV) is not Boostrix (DTaP)
        self.assertFalse(prefix_match_allowed("boostrix polio (sus iru 10x0,5 ml)", {"id": "b", "vaccine_type": "dtap"}))
        # Priorix (MMR) is not Priorix-Tetra (MMRV)
        self.assertFalse(prefix_match_allowed("priorix (plv isl 10x0,5 ml)", {"id": "p", "vaccine_type": "mmrv"}))
        # Hepatitis A vaccine is not the combined A+B record
        self.assertFalse(prefix_match_allowed("hepatitis-a-vaccin havrix adult wsp 1ml",
                                              {"id": "h", "vaccine_type": "hepa-hepb"}))

    def test_vaccine_query_same_type_allowed(self):
        self.assertTrue(prefix_match_allowed("vaxigrip tetra suspension", {"id": "f", "vaccine_type": "flu"}))

    def test_vaccine_query_untyped_row_refused(self):
        self.assertFalse(prefix_match_allowed("vaxigrip tetra suspension", {"id": "f", "vaccine_type": None}))

    def test_untypeable_vaccine_query_refused(self):
        # A vaccine we cannot type is never filed on any vaccine row by prefix
        self.assertFalse(prefix_match_allowed("imovax something", {"id": "i", "vaccine_type": "ipv"}))


class _Scraper(BaseScraper):
    SOURCE_ID = "src"
    SOURCE_NAME = "Test"
    BASE_URL = "https://example.test"
    COUNTRY = "Testland"
    COUNTRY_CODE = "TT"

    def fetch(self):
        return []

    def normalize(self, raw):
        return []


def _db(exact=None, prefix=None):
    """A drugs-table mock: exact-match query returns `exact`, prefix query
    returns `prefix`, insert returns a new id. Records which ran."""
    db = MagicMock()
    calls = {"ilike": [], "insert": []}

    def table(_name):
        q = MagicMock()
        state = {}
        q.select.side_effect = lambda *a, **k: q
        q.eq.side_effect = lambda *a, **k: (state.update(kind="exact"), q)[1]

        def ilike(col, pat):
            calls["ilike"].append(pat)
            state["kind"] = "prefix"
            return q
        q.ilike.side_effect = ilike
        q.order.side_effect = lambda *a, **k: q
        q.limit.side_effect = lambda *a, **k: q

        def insert(row):
            calls["insert"].append(row)
            state["kind"] = "insert"
            return q
        q.insert.side_effect = insert

        def execute():
            k = state.get("kind")
            data = {"exact": exact or [], "prefix": prefix or [], "insert": [{"id": "new-id"}]}[k]
            return MagicMock(data=data)
        q.execute.side_effect = execute
        return q

    db.table.side_effect = table
    return db, calls


class FindOrCreateDrug(unittest.TestCase):
    def test_salt_form_still_prefix_matches(self):
        db, calls = _db(prefix=[{"id": "amox", "generic_name": "Amoxicillin", "vaccine_type": None}])
        self.assertEqual(_Scraper(db_client=db)._find_or_create_drug("Amoxicillin trihydrate"), "amox")
        self.assertEqual(calls["ilike"], ["amoxicillin%"])
        self.assertEqual(calls["insert"], [])

    def test_generic_first_word_skips_prefix_and_auto_creates(self):
        db, calls = _db(prefix=[{"id": "hib", "generic_name": "Vaccino Haemophilus…", "vaccine_type": "hib"}])
        got = _Scraper(db_client=db)._find_or_create_drug("VACCIN GRIPAL INACTIVAT")
        self.assertEqual(got, "new-id")
        self.assertEqual(calls["ilike"], [])          # prefix tier never ran
        self.assertEqual(calls["insert"][0]["generic_name"], "Vaccin Gripal Inactivat")

    def test_cross_type_brand_prefix_auto_creates(self):
        db, calls = _db(prefix=[{"id": "boo", "generic_name": "Boostrix", "vaccine_type": "dtap"}])
        got = _Scraper(db_client=db)._find_or_create_drug("Boostrix Polio")
        self.assertEqual(got, "new-id")
        self.assertEqual(calls["ilike"], ["boostrix%"])
        self.assertEqual(len(calls["insert"]), 1)

    def test_exact_match_wins_before_any_guard(self):
        db, calls = _db(exact=[{"id": "exact"}])
        self.assertEqual(_Scraper(db_client=db)._find_or_create_drug("Vaccino antinfluenzale"), "exact")
        self.assertEqual(calls["ilike"], [])
        self.assertEqual(calls["insert"], [])


if __name__ == "__main__":
    unittest.main()
