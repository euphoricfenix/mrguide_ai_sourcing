"""Edge-case suite for search_db.py (stdlib unittest). python3 -m unittest test_search -v

The same scoring rules are ported to laravel/app/Support/VendorMatch.php and covered there
by laravel/tests/Unit/VendorMatchTest.php, so a rule change belongs in both.
"""
import json
import subprocess
import sys
import unittest

import search_db as S

FULL = S.WEIGHTS["location"]
DEG_KM = 6371 * 3.141592653589793 / 180   # km per degree of latitude


def vendor(city="Delhi", lat=None, lon=None, role="Supplier", products="milling machine"):
    return {"id": 1, "name": "V", "city": city, "lat": lat, "lon": lon, "role": role, "products": products}


class FtsQuery(unittest.TestCase):
    def test_words_become_prefix_terms(self):
        self.assertEqual(S.fts_query("PVC film"), "pvc* film*")

    def test_punctuation_and_operators_are_neutralised(self):
        for raw in ['"', "*", "-", "()", "a:b", "NEAR(x)", "c++", "  "]:
            q = S.fts_query(raw)
            self.assertNotRegex(q, r'["():^-]', raw)

    def test_empty_and_symbol_only(self):
        self.assertEqual(S.fts_query(""), "")
        self.assertEqual(S.fts_query("%_!"), "")


class Search(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.con = S.build()

    def test_fts_syntax_never_raises(self):
        # FTS5 operators typed by a buyer must not become syntax errors
        for q in ['"', "OR", "AND", "NOT", "NEAR", "and or not", "*", "c++", "a:b", "(", "1/2 inch",
                  "'; DROP TABLE companies; --", "पीवीसी", "ÉCROU", "x" * 500]:
            S.search(self.con, q)
            S.search(self.con, q, "company")

    def test_lowercase_keywords_are_plain_words(self):
        # "and" must be searched as a word, not treated as the AND operator
        self.assertEqual(S.search(self.con, "and"), S.search(self.con, "AND"))

    def test_empty_query_returns_nothing(self):
        self.assertEqual(S.search(self.con, ""), [])
        self.assertEqual(S.search(self.con, "   ", "company"), [])

    def test_case_and_order_insensitive(self):
        a = {r["id"] for r in S.search(self.con, "Hydraulic Hose")}
        self.assertTrue(a)
        self.assertEqual(a, {r["id"] for r in S.search(self.con, "hose HYDRAULIC")})

    def test_prefix_matching(self):
        self.assertTrue({r["id"] for r in S.search(self.con, "valve")} >= {r["id"] for r in S.search(self.con, "valves")})

    def test_all_words_required(self):
        both = {r["id"] for r in S.search(self.con, "safety gloves")}
        self.assertTrue(both <= {r["id"] for r in S.search(self.con, "safety")})
        self.assertTrue(both <= {r["id"] for r in S.search(self.con, "gloves")})

    def test_limit_and_no_duplicates(self):
        res = S.search(self.con, "industrial", limit=5)
        self.assertLessEqual(len(res), 5)
        res = S.search(self.con, "industrial")
        self.assertEqual(len(res), len({r["id"] for r in res}))

    def test_company_mode_is_name_only_and_needs_category(self):
        for c in S.search(self.con, "industries", "company"):
            self.assertIn("industr", c["name"].lower())
            self.assertTrue(c["category"])
        self.assertEqual(S.search(self.con, "gloves", "company"), [])  # product word, no company named that

    def test_rows_are_plain_dicts(self):
        self.assertIsInstance(S.search(self.con, "machine")[0], dict)


class SameCity(unittest.TestCase):
    def test_matches(self):
        for a, b in [("Delhi", "delhi"), ("DELHI", "New Delhi"), ("Bawana, Delhi", "Delhi"),
                     ("SOUTH EAST DELHI", "New Delhi"), ("GAUTAM BUDDHA NAGAR", "Noida"),
                     ("Gurgaon", "Gurugram"), ("  Noida ", "noida")]:
            self.assertTrue(S.same_city(a, b), (a, b))
            self.assertTrue(S.same_city(b, a), (b, a))

    def test_non_matches(self):
        for a, b in [("Mumbai", "Delhi"), ("Rewari", "Rewa"), ("Punjab", "Pune"), ("", "Delhi"),
                     ("Delhi", ""), (None, "Delhi"), ("", ""), ("Bagra", "Agra")]:
            self.assertFalse(S.same_city(a, b), (a, b))

    def test_regex_characters_in_city(self):
        self.assertFalse(S.same_city("Delhi", "(.*)"))
        self.assertTrue(S.same_city("Sector 62 (Noida)", "Noida"))


class Distance(unittest.TestCase):
    def test_same_point_is_zero_not_nan(self):
        self.assertEqual(S.km((28.6, 77.2), (28.6, 77.2)), 0)

    def test_known_distance(self):
        self.assertAlmostEqual(S.km((28.65, 77.17), (19.07, 72.88)), 1150, delta=30)  # Delhi -> Mumbai

    def test_symmetric_and_antipodal(self):
        self.assertAlmostEqual(S.km((10, 20), (30, 40)), S.km((30, 40), (10, 20)))
        self.assertAlmostEqual(S.km((0, 0), (0, 180)), 6371 * 3.141592653589793, delta=1)


class Location(unittest.TestCase):
    GPS = (28.0, 77.0)

    def at(self, km_north, **kw):
        return vendor(lat=self.GPS[0] + km_north / DEG_KM, lon=self.GPS[1], **kw)

    def test_radius_tiers_products(self):
        req = {"gps": self.GPS}
        for dist, pts in [(0, FULL), (199, FULL), (201, FULL // 2), (399, FULL // 2), (401, 0), (5000, 0)]:
            self.assertEqual(S.location(req, self.at(dist))[0], pts, dist)

    def test_radius_tiers_company(self):
        req = {"gps": self.GPS, "search_type": "company"}
        for dist, pts in [(49, FULL), (51, FULL // 2), (99, FULL // 2), (101, 0)]:
            self.assertEqual(S.location(req, self.at(dist))[0], pts, dist)

    def test_missing_or_blank_coords_are_neutral(self):
        for lat, lon in [(None, None), ("", ""), (28.0, None), (None, 77.0)]:
            self.assertEqual(S.location({"gps": self.GPS}, vendor(lat=lat, lon=lon)), (FULL // 2, "⚠ location not listed"))

    def test_string_coords_from_db(self):
        self.assertEqual(S.location({"gps": self.GPS}, vendor(lat="28.0", lon="77.0"))[0], FULL)

    def test_city_wins_over_gps(self):
        far_but_same_city = vendor(city="Delhi", lat=10.0, lon=70.0)
        self.assertEqual(S.location({"city": "Delhi", "gps": self.GPS}, far_but_same_city)[0], FULL)

    def test_city_miss_uses_gps_for_near(self):
        self.assertEqual(S.location({"city": "Delhi", "gps": self.GPS}, self.at(50, city="Noida"))[0], FULL // 2)
        self.assertEqual(S.location({"city": "Delhi", "gps": self.GPS}, self.at(900, city="Mumbai"))[0], 0)
        self.assertEqual(S.location({"city": "Delhi"}, vendor(city="Noida"))[0], 0)

    def test_unknown_vendor_city_message(self):
        self.assertEqual(S.location({"city": "Delhi"}, vendor(city=""))[1], "⚠ in unknown city, not Delhi")

    def test_messages(self):
        self.assertEqual(S.location({"city": "delhi"}, vendor(city="DELHI"))[1], "✓ in DELHI")
        self.assertEqual(S.location({"gps": self.GPS}, self.at(120))[1], "✓ 120 km away")
        self.assertEqual(S.location({"gps": self.GPS}, self.at(300))[1], "⚠ 300 km away")


class Scoring(unittest.TestCase):
    def test_product_only_is_100(self):
        (pct, s, _), = S.rank([vendor()], {"product": "machine"})
        self.assertEqual(pct, 100)
        self.assertEqual(list(s), ["product"])

    def test_type_is_case_insensitive_substring(self):
        self.assertEqual(S.score(vendor(products="CNC Milling Machine"), {"product": "m", "type": "milling"})["type"][0], S.WEIGHTS["type"])
        self.assertEqual(S.score(vendor(products="cnc milling"), {"product": "m", "type": "MILLING"})["type"][0], S.WEIGHTS["type"])
        self.assertEqual(S.score(vendor(products=None), {"product": "m", "type": "milling"})["type"][0], 0)

    def test_role_contains(self):
        req = {"product": "m", "role": "Manufacturer"}
        self.assertEqual(S.score(vendor(role="Manufacturer & Supplier"), req)["role"][0], S.WEIGHTS["role"])
        self.assertEqual(S.score(vendor(role="Supplier"), req)["role"], (0, "⚠ Supplier (you wanted Manufacturer)"))
        self.assertEqual(S.score(vendor(role=None), req)["role"][0], 0)

    def test_empty_preferences_are_not_criteria(self):
        s = S.score(vendor(), {"product": "m", "type": "", "role": None, "city": "", "gps": None})
        self.assertEqual(list(s), ["product"])

    def test_pct_rounding_and_bounds(self):
        req = {"product": "m", "type": "lathe", "role": "Manufacturer", "city": "Mumbai"}
        (pct, s, _), = S.rank([vendor()], req)
        self.assertEqual(pct, round(100 * 40 / 70))   # only the product matched
        self.assertTrue(0 <= pct <= 100)

    def test_rank_order_and_stable_ties(self):
        rows = [vendor(city="Mumbai") | {"id": i} for i in range(5)] + [vendor(city="Delhi") | {"id": 9}]
        r = S.rank(rows, {"product": "m", "city": "Delhi"})
        self.assertEqual(r[0][2]["id"], 9)
        self.assertEqual([x[2]["id"] for x in r[1:]], [0, 1, 2, 3, 4])   # ties keep search order
        self.assertEqual(len(r), len(rows), "nothing is dropped")

    def test_outside_ignores_unknown_locations(self):
        req = {"product": "m", "gps": (28.0, 77.0)}
        far = vendor(lat=40.0, lon=77.0)                    # ~1300 km
        unknown = vendor(lat=None, lon=None)
        self.assertEqual(S.outside(S.rank([far, unknown, far], req)), 2)
        self.assertEqual(S.outside(S.rank([unknown], req)), 0)
        self.assertEqual(S.outside(S.rank([vendor()], {"product": "m"})), 0)

    def test_rank_empty(self):
        self.assertEqual(S.rank([], {"product": "x"}), [])

    def test_gps_on_real_rows_does_not_crash(self):
        con = S.build()
        r = S.rank(S.search(con, "machine"), {"product": "machine", "gps": (28.6, 77.2)})
        self.assertTrue(all(s["location"] == (FULL // 2, "⚠ location not listed") for _, s, _ in r))


class Facets(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.con = S.build()

    def test_role_menu_always_has_main_two(self):
        for q in ["gloves", "machine", "valves", "hydraulic"]:
            ids = [r["id"] for r in S.search(self.con, q)]
            roles = [r for r, _ in S.role_menu(self.con, ids)]
            self.assertEqual(roles[:2], ["Manufacturer", "Supplier"], q)
            self.assertNotIn("Other", roles)

    def test_subtype_options_split_the_set(self):
        for q in ["machine", "industrial", "safety"]:
            ids = [r["id"] for r in S.search(self.con, q)]
            for token, n in S.facet_subtype(self.con, ids):
                self.assertTrue(2 <= n < len(ids), (q, token, n))
                self.assertNotIn(token, {"machine", "industrial", "equipment"})


class Cli(unittest.TestCase):
    """Drive the interactive loop with piped input, as a buyer would type."""

    def run_cli(self, text):
        p = subprocess.run([sys.executable, "search_db.py"], input=text, capture_output=True, text=True, timeout=60)
        self.assertEqual(p.returncode, 0, p.stderr)
        return p.stdout

    def test_blank_quits(self):
        self.assertIn("blank to quit", self.run_cli("\n"))

    def test_eof_quits_cleanly(self):
        self.run_cli("machine\n")   # input ends mid-questions

    def test_no_match(self):
        self.assertIn("no matches", self.run_cli("zxqwv\n\n"))

    def test_company_prefix_without_name(self):
        self.assertIn("no matches", self.run_cli("company:\n\n"))

    def test_invalid_picks_are_skips(self):
        out = self.run_cli("machine\n99\nabc\nDelhi\n\n")
        self.assertIn("% match]", out)
        self.assertNotIn("you wanted", out)

    def test_full_flow(self):
        out = self.run_cli("gloves\n1\nDelhi\n\n")
        self.assertIn("best match", out)
        self.assertIn("(you wanted Manufacturer)", out)
        self.assertIn("✓ in Delhi", out)

    def test_company_flow(self):
        out = self.run_cli("company: raj\nNoida\n\n")
        self.assertIn("Raj Industries", out)
        self.assertIn("not Noida", out)

    def test_one_shot(self):
        p = subprocess.run([sys.executable, "search_db.py", "machine"], capture_output=True, text=True, timeout=60)
        self.assertIn("top matches", p.stdout)


class ExtractedDataSweep(unittest.TestCase):
    """Every product and keyword the LLM extracted, searched as a buyer would type it."""

    @classmethod
    def setUpClass(cls):
        cls.con = S.build()
        cls.queries = sorted({t for p in json.load(open("profiles_built.json"))
                              for t in p.get("products", []) + p.get("keywords", []) if t.strip()})

    def test_every_extracted_term(self):
        reqs = [{}, {"city": "Delhi"}, {"city": "Faridabad", "role": "Manufacturer"},
                {"gps": (28.6, 77.2)}, {"type": "machine", "city": "Mumbai"}]
        misses = []
        for q in self.queries:
            res = S.search(self.con, q)
            if not res:
                misses.append(q)
                continue
            self.assertEqual(len(res), len({r["id"] for r in res}), q)
            for extra in reqs:
                r = S.rank(res, {"product": q, **extra})
                self.assertEqual(len(r), len(res), q)                       # never drops
                pcts = [p for p, _, _ in r]
                self.assertEqual(pcts, sorted(pcts, reverse=True), q)        # closest first
                self.assertTrue(all(0 <= p <= 100 for p in pcts), q)
                self.assertTrue(all(reason[0] in "✓⚠" for _, s, _ in r for _, reason in s.values()), q)
        # a term the LLM extracted from a company should find that company
        self.assertLess(len(misses), len(self.queries) * 0.02, misses[:10])

    def test_every_company_name(self):
        for (name,) in self.con.execute("SELECT name FROM companies WHERE category != ''"):
            if S.fts_query(name):
                self.assertIn(name, [c["name"] for c in S.search(self.con, name, "company")], name)


if __name__ == "__main__":
    unittest.main()
