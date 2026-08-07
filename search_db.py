"""SQL-backed search: SQLite FTS5 + GROUP BY faceting.

The production-shaped version of facets.py. Instead of scanning all rows in memory with
substring matching, this uses a real full-text index (proper tokenization + bm25 relevance
ranking) and computes facet counts with GROUP BY. Ports 1:1 to MySQL FULLTEXT + GROUP BY
in the Laravel app. Stdlib only (sqlite3).

  python3 search_db.py            # interactive search
  python3 search_db.py "machine"  # one-shot
  python3 search_db.py test
"""
import csv
import sqlite3
import sys

from facets import role_of, area_of, subtype_tokens, enrichment  # one source of truth for fields


def build(path="Data.csv"):
    products, extra = enrichment()
    con = sqlite3.connect(":memory:")
    con.executescript("""
        CREATE TABLE companies(id INTEGER PRIMARY KEY, name TEXT, role TEXT, area TEXT, products TEXT);
        CREATE VIRTUAL TABLE fts USING fts5(blob);   -- tokenized full-text index
        CREATE TABLE tok(cid INTEGER, token TEXT);   -- product sub-type tokens (multi-valued facet)
    """)
    for i, r in enumerate(csv.DictReader(open(path)), 1):
        name = r["Name"]
        prods = products.get(name, [])
        blob = " ".join([name, r["Category"]] + prods + extra.get(name, []))
        con.execute("INSERT INTO companies VALUES (?,?,?,?,?)",
                    (i, name, role_of(r["Category"]) if r["Category"] else "Other",
                     area_of(r["Address"]), ", ".join(prods)))
        con.execute("INSERT INTO fts(rowid, blob) VALUES (?,?)", (i, blob))
        con.executemany("INSERT INTO tok VALUES (?,?)", [(i, t) for t in subtype_tokens(prods)])
    con.commit()
    return con


def fts_query(q):
    """Turn a raw search into a safe FTS5 prefix query: 'PVC film' -> 'pvc* film*'."""
    terms = [t for t in "".join(c if c.isalnum() else " " for c in q.lower()).split() if t]
    return " ".join(f"{t}*" for t in terms)


def search(con, q, limit=50):
    match = fts_query(q)
    if not match:
        return []
    return con.execute(
        """SELECT c.id, c.name, c.role, c.area, c.products
             FROM fts JOIN companies c ON c.id = fts.rowid
            WHERE fts MATCH ? ORDER BY bm25(fts) LIMIT ?""",   # bm25: lower = more relevant
        (match, limit),
    ).fetchall()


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
NCR = {"Faridabad", "Gurugram", "Noida"}


def buyer_region(loc):
    s = loc.lower()
    for city in ("gurgaon", "gurugram", "noida", "faridabad"):
        if city in s:
            return "Gurugram" if city.startswith("gur") else city.title()
    return "Delhi"  # default, incl. Delhi 110xxx pincodes / hub names


def vendor_region(area):
    return area if area in NCR else "Delhi"


def location_score(buyer_loc, vendor_area):
    """Full points for the same city; half for a different Delhi-NCR city — the near miss
    stays on the list as a suggestion ('in Faridabad, not Delhi') instead of being dropped."""
    same = buyer_region(buyer_loc) == vendor_region(vendor_area)
    return WEIGHTS["location"] if same else WEIGHTS["location"] // 2


def score(c, req):
    """Points per criterion for one candidate against the buyer's stated preferences.
    A missed preference scores 0 but the candidate is NOT dropped — it ranks lower."""
    _, _, role, area, products = c
    pts = {"product": WEIGHTS["product"]}                       # it matched the search
    if req.get("type"):
        pts["type"] = WEIGHTS["type"] if req["type"] in (products or "").lower() else 0
    if req.get("role"):
        pts["role"] = WEIGHTS["role"] if role == req["role"] else 0
    if req.get("delivery_location"):
        pts["location"] = location_score(req["delivery_location"], area)
    return pts


def rank(res, req):
    scored = [(sum(p.values()), p, c) for c, p in ((c, score(c, req)) for c in res)]
    scored.sort(key=lambda x: -x[0])   # closest fit first; search relevance is the tiebreak order
    return scored


def run(query):
    con = build()
    res = search(con, query)
    print(f'search "{query}"  ->  {len(res)} matches (ranked by relevance)\n')
    if len(res) > 3:
        fac = facet_role(con, [r[0] for r in res])
        if len(fac) >= 2:
            print("  Q: Are you looking for a manufacturer or a supplier?")
            print("     " + "   ·   ".join(f"{role} ({c})" for role, c in fac))
            print()
    print("  top matches:")
    show_matches(res)


def show_matches(res, limit=8):
    for _, name, role, area, prods in res[:limit]:
        print(f"   - {name[:46]:46} [{role} · {area}]")
        if prods:
            print(f"       products: {prods[:90]}{'…' if len(prods) > 90 else ''}")


def ask_choice(prompt, opts):
    """Numbered menu; returns the chosen value or None (skip/invalid). opts = [(value, count)]."""
    print(prompt)
    for i, (v, c) in enumerate(opts, 1):
        print(f"   {i}) {v}" + (f" ({c})" if c is not None else ""))
    print("   0) skip")
    ans = input("   pick #: ").strip()
    return opts[int(ans) - 1][0] if ans.isdigit() and 1 <= int(ans) <= len(opts) else None


def ask_preferences(con, res, req):
    """Ask the full path — but to capture PREFERENCES, not to filter. Nothing is dropped;
    the answers feed the score so we can still suggest the closest vendors."""
    ids = [r[0] for r in res]
    role = ask_choice("\nDo you prefer a manufacturer or a supplier?", role_menu(con, ids))
    if role:
        req["role"] = role
    sub = facet_subtype(con, ids)
    if len(sub) >= 2:
        kind = ask_choice("\nAny specific type?", sub)
        if kind:
            req["type"] = kind
    loc = input("\nDelivery location? (city / pincode) ").strip()
    if loc:
        req["delivery_location"] = loc
    qty = input("How much do you need? (e.g. 500 kg, 100 pcs) ").strip()
    if qty:
        req["quantity"] = qty
    when = ask_choice("When do you need delivery?",
                      [("Immediately", None), ("Within 7 days", None),
                       ("Within 15 days", None), ("Within 30 days", None)])
    if when:
        req["delivery_by"] = when


def explain(pts, req, role, area):
    """One ✓/⚠ line per criterion — why this vendor ranked here (PDF Step 6)."""
    bits = [f"✓ {req['product']}"]
    if "role" in pts:
        bits.append(f"✓ {role}" if pts["role"] else f"⚠ {role} (you wanted {req['role']})")
    if "type" in pts:
        bits.append(f"✓ {req['type']}" if pts["type"] else f"⚠ no '{req['type']}' listed")
    if "location" in pts:
        full = pts["location"] == WEIGHTS["location"]
        bits.append(f"✓ {area}" if full else f"⚠ {area} — near, not {buyer_region(req['delivery_location'])}")
    return "   ".join(bits)


def show_ranked(ranked, req, limit=6):
    cap = {k: req[k] for k in ("quantity", "delivery_by") if k in req}  # captured, not yet scored
    print(f"\n  closest matches" + (f" (also noted: {cap})" if cap else "") + ":")
    for total, pts, c in ranked[:limit]:
        _, name, role, area, products = c
        print(f"\n   {name[:46]:46} [score {total}]")
        print(f"      {explain(pts, req, role, area)}")
        if products:
            print(f"      products: {products[:80]}{'…' if len(products) > 80 else ''}")


def interactive():
    con = build()
    print("MR Guide search — type a product; blank to quit. e.g. machine, gloves, valves")
    while True:
        try:
            q = input("\nSearch: ").strip()
            if not q:
                break
            res = search(con, q)
            if not res:
                print("  no matches — try a different term")
                continue
            print(f"  {len(res)} candidates")
            req = {"product": q}
            ask_preferences(con, res, req)     # capture preferences — NO hard filtering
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
    assert len({r[0] for r in res}) == len(res), "duplicate ids in results"
    # SQL GROUP BY faceting: counts sum to <= result size, 'Other' excluded
    fac = facet_role(con, [r[0] for r in res])
    assert fac and sum(c for _, c in fac) <= len(res), fac
    assert all(role != "Other" for role, _ in fac)
    # product-clarification facet: tokens that split, never one held by all candidates
    ids = [r[0] for r in res]
    sub = facet_subtype(con, ids)
    assert all(2 <= c < len(ids) for _, c in sub), sub
    # scoring: exact fit outranks a mismatch, but the near miss is kept (suggested), not dropped
    req = {"product": "machine", "role": "Manufacturer", "delivery_location": "Delhi"}
    exact = (1, "X", "Manufacturer", "Rohini", "milling machine")
    near = (2, "Y", "Supplier", "Faridabad", "milling machine")
    assert sum(score(exact, req).values()) > sum(score(near, req).values())
    assert location_score("Delhi", "Faridabad") > 0, "near location must stay suggestable"
    assert location_score("Delhi", "Rohini") == WEIGHTS["location"], "same region = full"
    r = rank([near, exact], req)
    assert r[0][2] == exact and near in [x[2] for x in r], "near miss kept, ranked below exact"
    # role menu always offers Manufacturer + Supplier, even when results are all one role
    menu = role_menu(con, [r[0] for r in search(con, "gloves")])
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
