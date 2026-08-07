"""Auto-generate follow-up questions from what actually VARIES in the search results.

A vague search ("PVC film") is turned into a structured requirement by asking 2-3 questions.
Each question is derived from real variation in the candidate set, so every answer provably
narrows it — no scripted bank, no LLM. Questions capture buyer INTENT along these dimensions:

  role    - make it or sell it?  manufacturer / supplier / wholesaler / dealer / service
  subtype - which kind?          from the clean product lists (LLM output, profiles_built.json)
  area    - where?               Delhi/NCR industrial hub from the address

role + area exist for all 113 rows today; subtype lights up as the LLM batch fills in products.

  python3 facets.py "industrial equipment"
  python3 facets.py test
"""
import csv
import json
import math
import os
import re
import sys
from collections import Counter

AREAS = ["Mangolpuri", "Naraina", "Okhla", "Ajmeri Gate", "Chawri Bazar", "Chandni Chowk",
         "Rohini", "Uttam Nagar", "Nangloi", "Mundka", "Najafgarh", "Dwarka", "Karol Bagh",
         "Mayapuri", "Peera Garhi", "Kirari", "Pitampura", "Sultanpuri", "Janakpuri",
         "Vikaspuri", "Tilak Nagar", "Faridabad", "Gurugram", "Noida"]

# category role-word -> buyer-facing intent. Order matters: 'manufacturer' wins over 'supplier'.
ROLES = [("manufactur", "Manufacturer"), ("wholesaler", "Wholesaler"), ("distributor", "Dealer"),
         ("dealer", "Dealer"), ("supplier", "Supplier"), ("repair", "Service"),
         ("service", "Service"), ("store", "Store"), ("shop", "Store")]

SUBTYPE_STOP = {"with", "and", "for", "the", "machine", "machines", "products", "product",
                "industrial", "equipment", "system", "systems"}


def role_of(category):
    c = category.lower()
    return next((label for key, label in ROLES if key in c), "Other")


def area_of(address):
    return next((a for a in AREAS if a.lower() in address.lower()), "Other")


def subtype_tokens(products):
    """Clean product list -> distinguishing words. 'Hand Gloves' -> {'gloves'}."""
    return {w for p in products for w in re.findall(r"[a-z]+", p.lower())
            if len(w) > 3 and w not in SUBTYPE_STOP}


def enrichment():
    """Per company: clean product list, and everything else that should be searchable
    (keywords, crawled headings). Shared by the in-memory prototype and the SQLite version."""
    products, extra = {}, {}
    if os.path.exists("profiles_built.json"):
        for p in json.load(open("profiles_built.json")):
            products[p["company_name"]] = p.get("products", [])
            extra.setdefault(p["company_name"], []).extend(p.get("keywords", []))
    if os.path.exists("profiles_extracted.json"):
        for r in json.load(open("profiles_extracted.json")):
            e = r.get("extracted")
            if e and not e.get("blocked"):
                bag = extra.setdefault(r["company_name"], [])
                bag.append(e.get("meta_keywords", ""))
                bag.extend(e.get("headings", []))
    return products, extra


def load(path="Data.csv"):
    products, extra = enrichment()
    rows = []
    for r in csv.DictReader(open(path)):
        name = r["Name"]
        # search over everything we know, not just the generic category, so real product
        # terms ("gloves", "valves", "PVC film") actually match a supplier.
        blob = " ".join([name, r["Category"]] + products.get(name, []) + extra.get(name, [])).lower()
        rows.append({
            "name": name,
            "blob": blob,
            "role": {role_of(r["Category"])} if r["Category"] else {"Other"},
            "area": {area_of(r["Address"])},
            "subtype": subtype_tokens(products.get(name, [])),
        })
    return rows


# Data-derived facets that actually PRUNE the set. Role leads (biggest buyer fork).
# Quantity is NOT here — it has no vendor data to split on yet, so it's captured
# separately (see interactive) until onboarding adds MOQ. Area still shown on results.
# ponytail: weights are the tuning knob if ordering feels off.
DIMS = [
    ("Are you looking for a manufacturer or a supplier?", "role", 1.3),
    ("Which type do you need?", "subtype", 1.0),
]


# How many NARROWING questions to ask during search. 1 = single best-splitting question,
# then let the scoring engine rank the rest ("best supplier in 30 seconds"). Raise later
# once richer metadata (post-onboarding) makes a 2nd question worth the friction.
MAX_Q = 1


def search(rows, q):
    q = q.lower()
    return [r for r in rows if q in r["blob"]]


def options(cands, dim):
    """Facet values that actually split the set: held by >=2 candidates but not all,
    and not the 'Other' catch-all (never a meaningful answer)."""
    n = len(cands)
    c = Counter(v for r in cands for v in r[dim] if v != "Other")
    return [(v, k) for v, k in c.most_common() if 2 <= k < n]


def split_score(opts):
    if len(opts) < 2:
        return 0.0
    tot = sum(k for _, k in opts)
    return -sum((k / tot) * math.log2(k / tot) for _, k in opts)  # entropy: higher = better split


def coverage(cands, dim):
    """Fraction of candidates that actually carry a value in this dimension. Gating on a
    low-coverage facet (e.g. sub-type known for only 9 of 113) silently drops everyone
    without data — so a question is only safe to lead with if most candidates have it."""
    return sum(1 for r in cands if any(v != "Other" for v in r[dim])) / len(cands)


def questions(cands):
    ranked = []
    for label, dim, weight in DIMS:
        opts = options(cands, dim)
        s = split_score(opts)
        if s > 0:
            ranked.append((s * weight * coverage(cands, dim), label, dim, opts))
    ranked.sort(reverse=True, key=lambda x: x[0])
    return ranked


def show(cands, top=3):
    for _, label, _, opts in questions(cands)[:top]:
        print(f"  {label}\n      " + "   ·   ".join(f"{v} ({k})" for v, k in opts[:4]))


def run(query):
    rows = load()
    cands = search(rows, query)
    print(f'search "{query}"  ->  {len(cands)} suppliers\n')
    if not cands:
        return
    print("auto-generated intent questions (counts prove each option really splits the set):")
    show(cands)
    qs = questions(cands)
    if qs:
        _, label, dim, opts = qs[0]
        pick = opts[0][0]
        pruned = [c for c in cands if pick in c[dim]]
        print(f'\nbuyer answers "{pick}"  ->  {len(cands)} narrowed to {len(pruned)}')
        if len(pruned) > 3 and questions(pruned):
            print("next question:")
            show(pruned, top=1)


def one(v):  # unwrap a single-valued facet set for display
    return next(iter(v))


def interactive():
    rows = load()
    print("MR Guide search — type a product (blank to quit). e.g. machine, safety, gloves, valves")
    while True:
        try:
            q = input("\nSearch: ").strip()
            if not q:
                break
            cands = search(rows, q)
            if not cands:
                print("  no suppliers match — try a broader or different term")
                continue
            print(f"  {len(cands)} suppliers match")
            req = {"product": q}
            rnd = 1
            while len(cands) > 3 and rnd <= MAX_Q:  # one best-splitting question, then rank
                qs = questions(cands)
                if not qs:
                    break
                _, label, dim, opts = qs[0]
                print(f"\nQ{rnd}: {label}")
                for i, (v, k) in enumerate(opts[:5], 1):
                    print(f"   {i}) {v} ({k})")
                print("   0) skip / show all")
                ans = input("   pick #: ").strip()
                if ans in ("0", ""):
                    break
                if not (ans.isdigit() and 1 <= int(ans) <= len(opts[:5])):
                    print("   ? pick a listed number")
                    continue
                v = opts[int(ans) - 1][0]
                cands = [c for c in cands if v in c[dim]]
                req[dim] = v
                print(f"   -> {len(cands)} left")
                rnd += 1
            # quantity: captured for the inquiry, not a filter (no vendor MOQ yet)
            qty = input(f"\nQ{rnd}: How much do you need? (e.g. 500 kg, 100 pcs) ").strip()
            if qty:
                req["quantity"] = qty
            print(f"\n  requirement captured: {req}")
            print(f"  {len(cands)} matching suppliers:")
            for c in sorted(cands, key=lambda r: (one(r["role"]), one(r["area"]))):
                print(f"   - {c['name'][:46]:46} [{one(c['role'])} · {one(c['area'])}]")
        except (EOFError, KeyboardInterrupt):
            break
    print()


def test():
    assert role_of("Manufacturer in Delhi") == "Manufacturer"
    assert role_of("Industrial equipment supplier in Delhi") == "Supplier"
    assert role_of("Industrial spares & products wholesaler in Delhi") == "Wholesaler"
    assert role_of("Hydraulic repair service in Delhi") == "Service"
    assert subtype_tokens(["Hand Gloves", "Safety Masks"]) == {"hand", "gloves", "safety", "masks"}
    # balanced split beats dominated; 'Other' never offered
    assert split_score([("a", 5), ("b", 5)]) > split_score([("a", 9), ("b", 2)])
    fake = [{"role": {"Manufacturer"}, "area": {"Other"}, "subtype": set()},
            {"role": {"Supplier"}, "area": {"Other"}, "subtype": set()},
            {"role": {"Supplier"}, "area": {"Rohini"}, "subtype": set()}]
    assert options(fake, "role") == [("Supplier", 2)], options(fake, "role")
    assert options(fake, "area") == [], "Other must not be offered, singletons excluded"
    # enriched search: real product terms must match, not just category words
    if os.path.exists("profiles_built.json"):
        assert search(load(), "valves"), "product-term search should hit enriched product data"
    # low-coverage facet must not outrank a full-coverage one (over-prune guard)
    mixed = [{"role": {"Manufacturer"}, "subtype": {"press"}, "area": {"Other"}},
             {"role": {"Supplier"}, "subtype": set(), "area": {"Other"}},
             {"role": {"Manufacturer"}, "subtype": set(), "area": {"Other"}},
             {"role": {"Supplier"}, "subtype": set(), "area": {"Other"}}]
    assert questions(mixed)[0][2] == "role", "role (full coverage) should lead over sparse subtype"
    # a real search yields a role question and answering it prunes
    cands = search(load(), "industrial equipment")
    qs = questions(cands)
    assert qs, "expected at least one question"
    _, _, dim, opts = qs[0]
    assert len([c for c in cands if opts[0][0] in c[dim]]) < len(cands)
    print("ok")


if __name__ == "__main__":
    arg = sys.argv[1] if len(sys.argv) > 1 else ""
    if arg == "test":
        test()
    elif arg:
        run(arg)          # one-shot:  python3 facets.py "machine"
    else:
        interactive()     # live loop:  python3 facets.py
