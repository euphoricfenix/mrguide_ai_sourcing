"""SQL-backed search: SQLite FTS5 + GROUP BY faceting + scoring.

Mirrors the production Laravel search (HomeSearchResult, see laravel/): two search types
('products_services' and 'company'), a selected city, and a GPS radius (200 km for
products/services, 50 km for companies). Production uses city and GPS as hard filters. Here
they are scored: vendors outside the city or radius stay on the list, ranked lower, with the
gap explained. laravel/app/Support/VendorMatch.php ports score/location/rank 1:1. Stdlib only (sqlite3).

  python3 search_db.py            # interactive search ('company: <name>' for company search)
  python3 search_db.py "machine"  # one-shot
  python3 search_db.py test
"""
import csv
import math
import re
import sqlite3
import sys

from facets import role_of, area_of, subtype_tokens, enrichment  # one source of truth for fields

NCR = {"Faridabad", "Gurugram", "Noida"}  # everything else in Data.csv is Delhi


def build(path="Data.csv"):
    products, extra = enrichment()
    con = sqlite3.connect(":memory:")
    con.row_factory = sqlite3.Row
    con.executescript("""
        CREATE TABLE companies(id INTEGER PRIMARY KEY, name TEXT, category TEXT, role TEXT,
                               area TEXT, city TEXT, products TEXT);
        CREATE VIRTUAL TABLE fts USING fts5(name, blob);  -- tokenized full-text index
        CREATE TABLE tok(cid INTEGER, token TEXT);        -- product sub-type tokens (multi-valued facet)
    """)
    for i, r in enumerate(csv.DictReader(open(path)), 1):
        name = r["Name"]
        prods = products.get(name, [])
        area = area_of(r["Address"])
        con.execute("INSERT INTO companies VALUES (?,?,?,?,?,?,?)",
                    (i, name, r["Category"], role_of(r["Category"]) if r["Category"] else "Other",
                     area, area if area in NCR else "Delhi", ", ".join(prods)))
        con.execute("INSERT INTO fts(rowid, name, blob) VALUES (?,?,?)",
                    (i, name, " ".join([r["Category"]] + prods + extra.get(name, []))))
        con.executemany("INSERT INTO tok VALUES (?,?)", [(i, t) for t in subtype_tokens(prods)])
    con.commit()
    return con


def fts_query(q):
    """Turn a raw search into a safe FTS5 prefix query: 'PVC film' -> 'pvc* film*'."""
    terms = [t for t in "".join(c if c.isalnum() else " " for c in q.lower()).split() if t]
    return " ".join(f"{t}*" for t in terms)


def search(con, q, search_type="products_services", limit=50):
    """products_services: match everything we know about the vendor (products, keywords,
    category). company: match the company name only, and only vendors that have a category
    (production: sub_cat_child_id is set). Neither filters by location; that is scored."""
    match = fts_query(q)
    if not match:
        return []
    company = search_type == "company"
    rows = con.execute(
        f"""SELECT c.* FROM fts JOIN companies c ON c.id = fts.rowid
             WHERE fts MATCH ? {"AND c.category != ''" if company else ""}
             ORDER BY bm25(fts) LIMIT ?""",   # bm25: lower = more relevant
        (f"name : ({match})" if company else match, limit),
    ).fetchall()
    return [dict(r) for r in rows]


def facet_role(con, ids):
    ph = ",".join("?" * len(ids))
    return con.execute(
        f"""SELECT role, COUNT(*) FROM companies
             WHERE id IN ({ph}) AND role != 'Other'
             GROUP BY role ORDER BY 2 DESC""",
        ids,
    ).fetchall()


def role_menu(con, ids):
    """Role options as a PREFERENCE menu (not a filter): always offers Manufacturer and
    Supplier plus any other roles present, each annotated with its count in the results —
    so a buyer can prefer a role we have 0 of and still see the closest alternatives."""
    ph = ",".join("?" * len(ids))
    counts = dict(con.execute(
        f"SELECT role, COUNT(*) FROM companies WHERE id IN ({ph}) AND role != 'Other' GROUP BY role",
        ids).fetchall())
    roles = list(dict.fromkeys(["Manufacturer", "Supplier"] + list(counts)))  # main two always shown
    return [(r, counts.get(r, 0)) for r in roles]


def facet_subtype(con, ids):
    """Product-clarification options: sub-type tokens that split the set (held by some but
    not all candidates). GROUP BY over the multi-valued token table."""
    ph = ",".join("?" * len(ids))
    return con.execute(
        f"""SELECT token, COUNT(DISTINCT cid) FROM tok
             WHERE cid IN ({ph}) GROUP BY token
             HAVING COUNT(DISTINCT cid) >= 2 AND COUNT(DISTINCT cid) < ?
             ORDER BY 2 DESC LIMIT 5""",
        ids + [len(ids)],
    ).fetchall()


# Scoring weights (PDF Step 5, restricted to what we can compute today). The rest —
# MOQ, grade, delivery-time, trust, response — score 0 until vendors declare them.
WEIGHTS = {"product": 40, "type": 10, "role": 10, "location": 10}
UNKNOWN = "⚠ location not listed"
RADIUS_KM = {"products_services": 200, "company": 50}  # production's GPS radius per search type
CITY_ALIASES = {"new delhi": "delhi", "gautam buddha nagar": "noida", "gurgaon": "gurugram"}  # production vendors.city is free text


def same_city(a, b):
    """Either city name contains the other as whole words, ignoring case and aliases:
    'New Delhi' ~ 'Bawana, Delhi', but 'Rewa' is not 'Rewari'."""
    a, b = (a or "").strip().lower(), (b or "").strip().lower()
    for k, v in CITY_ALIASES.items():
        a, b = a.replace(k, v), b.replace(k, v)
    within = lambda x, y: re.search(rf"\b{re.escape(y)}\b", x) is not None
    return bool(a and b) and (within(a, b) or within(b, a))


def km(a, b):
    """Great-circle distance, same formula as the production GPS filter (6371 * ACOS(...))."""
    (la1, lo1), (la2, lo2) = [(math.radians(x), math.radians(y)) for x, y in (a, b)]
    c = math.cos(la1) * math.cos(la2) * math.cos(lo2 - lo1) + math.sin(la1) * math.sin(la2)
    return 6371 * math.acos(max(-1.0, min(1.0, c)))


def location(req, v):
    """Production drops vendors outside the selected city or GPS radius. Here they are scored:
    in the city or radius = full, a near miss = half, far = 0, and all of them stay listed."""
    full, radius = WEIGHTS["location"], RADIUS_KM[req.get("search_type", "products_services")]
    city, gps = req.get("city"), req.get("gps")
    lat, lon = v.get("lat"), v.get("lon")   # prototype rows have none; production rows may be null/''
    d = km(gps, (float(lat), float(lon))) if gps and lat not in (None, "") and lon not in (None, "") else None
    if city:
        if same_city(v["city"], city):
            return full, f"✓ in {v['city']}"
        near = d is not None and d <= radius
        return (full // 2 if near else 0), f"⚠ in {v['city'] or 'unknown city'}, not {city}"
    if d is None:
        return full // 2, UNKNOWN   # production keeps these; neutral score
    pts = full if d <= radius else full // 2 if d <= 2 * radius else 0
    return pts, f"{'✓' if pts == full else '⚠'} {d:.0f} km away"


def score(c, req):
    """(points, reason) per criterion the buyer specified (PDF Step 5 + 6). A miss scores 0
    but the vendor is NOT dropped — it ranks lower, and the reason says why."""
    s = {"product": (WEIGHTS["product"], f"✓ {req['product']}")}   # it matched the search
    if req.get("type"):
        hit = req["type"].lower() in (c["products"] or "").lower()
        s["type"] = (WEIGHTS["type"], f"✓ {req['type']}") if hit else (0, f"⚠ no '{req['type']}' listed")
    if req.get("role"):
        hit = req["role"].lower() in (c["role"] or "").lower()  # "Manufacturer & Supplier" has both
        s["role"] = (WEIGHTS["role"], f"✓ {c['role']}") if hit else (0, f"⚠ {c['role']} (you wanted {req['role']})")
    if req.get("city") or req.get("gps"):
        s["location"] = location(req, c)
    return s


def rank(res, req):
    """[(match %, score, row)], closest fit first; bm25 order is the tiebreak (stable sort).
    Match % is against the criteria the buyer actually gave, so it stays honest while
    MOQ/grade/trust are unscored."""
    out = []
    for c in res:
        s = score(c, req)
        pct = round(100 * sum(p for p, _ in s.values()) / sum(WEIGHTS[k] for k in s))
        out.append((pct, s, c))
    out.sort(key=lambda x: -x[0])
    return out


def outside(ranked):
    """Matches outside the buyer's area, the ones production would have hidden. Unknown
    locations don't count."""
    return sum("location" in s and s["location"][0] < WEIGHTS["location"] and s["location"][1] != UNKNOWN
               for _, s, _ in ranked)


def run(query):
    con = build()
    res = search(con, query)
    print(f'search "{query}"  ->  {len(res)} matches (ranked by relevance)\n')
    if len(res) > 3:
        fac = facet_role(con, [r["id"] for r in res])
        if len(fac) >= 2:
            print("  Q: Are you looking for a manufacturer or a supplier?")
            print("     " + "   ·   ".join(f"{role} ({c})" for role, c in fac))
            print()
    print("  top matches:")
    show_matches(res)


def show_matches(res, limit=8):
    for c in res[:limit]:
        print(f"   - {c['name'][:46]:46} [{c['role']} · {c['area']}]")
        if c["products"]:
            print(f"       products: {c['products'][:90]}{'…' if len(c['products']) > 90 else ''}")


def ask_choice(prompt, opts):
    """Numbered menu; returns the chosen value or None (skip/invalid). opts = [(value, count)]."""
    print(prompt)
    for i, (v, c) in enumerate(opts, 1):
        print(f"   {i}) {v}" + (f" ({c})" if c is not None else ""))
    print("   0) skip")
    ans = input("   pick #: ").strip()
    return opts[int(ans) - 1][0] if ans.isdigit() and 1 <= int(ans) <= len(opts) else None


def ask_location(req):
    """Production reads the session's selected city (or GPS, covered by test()). Ask the city."""
    loc = input("\nDelivery location? (city) ").strip()
    if loc:
        req["city"] = loc


def ask_preferences(con, res, req):
    """Ask the full path — but to capture PREFERENCES, not to filter. Nothing is dropped;
    the answers feed the score so we can still suggest the closest vendors."""
    ids = [r["id"] for r in res]
    role = ask_choice("\nDo you prefer a manufacturer or a supplier?", role_menu(con, ids))
    if role:
        req["role"] = role
    sub = facet_subtype(con, ids)
    if len(sub) >= 2:
        kind = ask_choice("\nAny specific type?", sub)
        if kind:
            req["type"] = kind
    ask_location(req)


def show_ranked(ranked, req, limit=6):
    """AI Match Report (matching docks): headline, closest vendors with why, and how many
    of them are outside the buyer's city — the ones production would have hidden."""
    n = len(ranked)
    print(f"\n  {n} supplier{'s' * (n != 1)}, best match {ranked[0][0]}%")
    away = outside(ranked)
    if away:
        print(f"  outside your area: {away}, kept as suggestions")
    for pct, s, c in ranked[:limit]:
        print(f"\n   {c['name'][:46]:46} [{pct}% match]")
        print("      " + "   ".join(reason for _, reason in s.values()))
        if c["products"]:
            print(f"      products: {c['products'][:80]}{'…' if len(c['products']) > 80 else ''}")


def interactive():
    con = build()
    print("MR Guide search — type a product, or 'company: <name>'; blank to quit.")
    while True:
        try:
            q = input("\nSearch: ").strip()
            if not q:
                break
            stype = "products_services"
            if q.lower().startswith("company:"):
                stype, q = "company", q.split(":", 1)[1].strip()
            res = search(con, q, stype)
            if not res:
                print("  no matches — try a different term")
                continue
            print(f"  {len(res)} candidates")
            req = {"product": q, "search_type": stype}
            if stype == "company":
                ask_location(req)              # looking up a name: only location matters
            else:
                ask_preferences(con, res, req)  # capture preferences — NO hard filtering
            show_ranked(rank(res, req), req)   # score everyone, closest first, with why
        except (EOFError, KeyboardInterrupt):
            break
    print()


def test():
    con = build()
    # FTS finds real product terms (not just category words)
    assert search(con, "valves"), "FTS should find valves"
    assert search(con, "gloves"), "FTS should find gloves"
    # tokenized, not substring: a nonsense term matches nothing
    assert not search(con, "zxqwv"), "nonsense should not match"
    # results are relevance-ranked and de-duplicated by id
    res = search(con, "machine")
    assert len(res) > 3, res
    assert len({r["id"] for r in res}) == len(res), "duplicate ids in results"
    # company search matches names only, and only vendors with a category
    comp = search(con, "raj", "company")
    assert comp and all("raj" in c["name"].lower() and c["category"] for c in comp), comp
    assert len(search(con, "gloves", "company")) < len(search(con, "gloves")), "company = name only"
    # SQL GROUP BY faceting: counts sum to <= result size, 'Other' excluded
    fac = facet_role(con, [r["id"] for r in res])
    assert fac and sum(c for _, c in fac) <= len(res), fac
    assert all(role != "Other" for role, _ in fac)
    # product-clarification facet: tokens that split, never one held by all candidates
    ids = [r["id"] for r in res]
    sub = facet_subtype(con, ids)
    assert all(2 <= c < len(ids) for _, c in sub), sub
    # distance: same formula as production; Delhi -> Noida is ~25 km
    assert 20 < km((28.65, 77.17), (28.54, 77.39)) < 30
    # location is scored, never filtered
    delhi = {"city": "Delhi", "lat": 28.65, "lon": 77.17}
    noida = {"city": "Noida", "lat": 28.54, "lon": 77.39}
    far = {"city": "Mumbai", "lat": 19.07, "lon": 72.88}
    unknown = {"city": "", "lat": None, "lon": None}
    full = WEIGHTS["location"]
    assert location({"city": "delhi"}, delhi)[0] == full, "city match ignores case"
    assert same_city("New Delhi", "Delhi") and same_city("Bawana, Delhi", "delhi")
    assert same_city("GAUTAM BUDDHA NAGAR", "Noida") and not same_city("", "Delhi")
    assert same_city("SOUTH EAST DELHI", "New Delhi") and not same_city("Mumbai", "Delhi")
    assert location({"city": "Delhi"}, noida)[0] == 0, "other city, no GPS: 0 but kept"
    assert location({"city": "Delhi", "gps": (28.65, 77.17)}, noida)[0] == full // 2, "near miss"
    assert location({"gps": (28.65, 77.17)}, noida)[0] == full, "inside 200 km radius"
    assert location({"gps": (28.65, 77.17), "search_type": "company"}, noida)[0] == full, "25 < 50 km"
    assert location({"gps": (28.65, 77.17)}, far)[0] == 0, "1100+ km: 0 points"
    assert location({"gps": (28.65, 77.17)}, unknown)[0] == full // 2, "no coords: neutral"
    # scoring: exact fit outranks a mismatch, the near miss is kept (suggested), not dropped
    req = {"product": "machine", "role": "Manufacturer", "city": "Delhi"}
    exact = {**delhi, "role": "Manufacturer", "products": "milling machine"}
    near = {**noida, "role": "Supplier", "products": "milling machine"}
    r = rank([near, exact], req)
    assert r[0][2] is exact and r[0][0] == 100, r[0]
    assert near in [x[2] for x in r] and r[1][0] < 100, "near miss kept, ranked below exact"
    assert "not Delhi" in r[1][1]["location"][1], r[1][1]
    # role menu always offers Manufacturer + Supplier, even when results are all one role
    menu = role_menu(con, [r["id"] for r in search(con, "gloves")])
    assert {"Manufacturer", "Supplier"} <= {r for r, _ in menu}, menu
    print("ok")


if __name__ == "__main__":
    arg = sys.argv[1] if len(sys.argv) > 1 else ""
    if arg == "test":
        test()
    elif arg:
        run(arg)
    else:
        interactive()
