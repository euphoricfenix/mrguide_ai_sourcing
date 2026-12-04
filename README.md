# MR Guide — AI Sourcing Prototype

A working prototype of the MR Guide B2B sourcing pipeline: take a list of companies,
**crawl** their websites, **build** structured profiles with an LLM, and **search** them
with intent questions and a scoring engine that suggests the closest vendors — not just
exact matches.

Built as a **de-risking prototype and data-seeding tool** for the production Laravel app.
It's stdlib-only Python (no `pip install`), and every stage maps directly to how it would
be rebuilt in Laravel + MySQL.

> **Engineering guide:** architecture, data flow, sequence diagrams, database, scoring spec and
> rollout are in [`docs/ENGINEERING.md`](docs/ENGINEERING.md).
>
> The design targets live in the repo: `B2B AI Features Guide.pdf` (matching + scoring
> engine), `matching docks.docx` (decision-support / closest-match), `profile_info.pdf`
> (vendor onboarding form). Sequencing rationale is in [`BUILD_PLAN.md`](BUILD_PLAN.md).

---

## Pipeline

```
Data.csv ──▶ profiles_extracted.json ──▶ profiles_built.json ──▶ search
(113 rows:   (crawl 71 sites: 51 usable,   (LLM: 50 profiles,     (SQLite FTS5
 name,cat,    20 down/blocked/thin)         products+desc, 0        + scoring +
 phone,addr,  extract_profiles.py           boundary leaks)         questions)
 website)                                   process_profile.py      search_db.py
```

- **Discoverable vs declared** is the load-bearing rule: the LLM writes prose and picks
  products from crawled facts, but **never invents** MOQ / grade / delivery / trust — those
  are declared by vendors at onboarding. Enforced in code, not just the prompt.
- **Search scores, it doesn't filter.** Questions capture *preferences*; every candidate is
  scored and ranked closest-first, so a near miss (other location, different role) is shown
  as a suggestion with the gap explained — never dropped.

---

## Requirements

- **Python 3.8+** — standard library only, no packages to install.
- **curl** — for the crawl stage (preinstalled on macOS/Linux).
- **SQLite with FTS5** — bundled with the Python on macOS; standard on most Linux.
- **An LLM endpoint** — only for the profile-building stage. Any OpenAI-compatible API
  (Groq, DeepSeek, HuggingFace router, or local Ollama). Not needed to *run search* on the
  data that's already generated.

Verify your environment:

```bash
python3 --version
python3 -c "import sqlite3; sqlite3.connect(':memory:').execute('CREATE VIRTUAL TABLE t USING fts5(x)'); print('FTS5 ok')"
```

---

## Quick start

The data is already generated, so you can search immediately:

```bash
python3 search_db.py            # interactive search — a product, or "company: <name>"
python3 search_db.py "machine"  # one-shot
python3 search_db.py test       # self-check
python3 -m unittest test_search # full edge-case suite
```

Try `machine`, `gloves`, `hydraulic`, `valves`, `safety`.

---

## Running the full pipeline from scratch

Each script has a `test` sub-command (a stdlib `assert`-based self-check) and no external
dependencies except the LLM stage.

The input is `Data.csv` — 113 companies (name, category, phone, address, website).

### 1. Crawl the websites → extracted facts

Fetches each company site (via curl), extracts title/meta/headings/products/emails, parses
the address into pincode/city/state, and buckets each row **ok / down / blocked / thin**.

```bash
python3 extract_profiles.py             # all real-website rows -> profiles_extracted.json
python3 extract_profiles.py --sample 6  # first 6, for a quick check
python3 extract_profiles.py test
```

Yield: of 71 real sites, ~51 are usable; the rest are down (dead sites), JS-walled
(Cloudflare), or empty-rendered. Those stay skeletons until onboarding or a headless crawler.

### 2. Build profiles with an LLM → structured profiles

Turns extracted facts into a profile (description, SEO, keywords, products, FAQs, category).
**Provider-agnostic** — pick any OpenAI-compatible endpoint via env vars. Retries on
rate-limit (429/503). Skips thin/blocked rows so it never hallucinates from a name alone.

Pick one endpoint, either by copying `.env.example` to `.env` and loading it
(`set -a; . ./.env; set +a`), or by exporting directly:

```bash
# Groq (free tier, fast, cloud)
export LLM_BASE_URL=https://api.groq.com/openai/v1
export LLM_KEY=gsk_...
export LLM_MODEL=llama-3.3-70b-versatile

# DeepSeek (cheap paid)
export LLM_BASE_URL=https://api.deepseek.com
export LLM_KEY=sk-...
export LLM_MODEL=deepseek-chat

# Local + free (no API key; needs `ollama serve` + `ollama pull qwen2.5:7b`)
export LLM_BASE_URL=http://localhost:11434/v1
export LLM_KEY=ollama
export LLM_MODEL=qwen2.5:7b
```

Then:

```bash
python3 process_profile.py      # profiles_extracted.json -> profiles_built.json
python3 process_profile.py test # offline, no API call
```

### 3. Search

Loads the profiles into an in-memory SQLite DB (FTS5 index + facet tables), then runs the
search + question funnel + scoring engine.

```bash
python3 search_db.py
```

Flow per search: full-text match → ask preferences (manufacturer/supplier, product type,
delivery location) → **score every candidate** → show closest
first with a ✓/⚠ reason line per criterion.

---

## Files

| File | What it is |
|---|---|
| `search_db.py` | **Main.** SQLite FTS5 search + scoring engine + question funnel. Mirrors the production search (see below). |
| `test_search.py` | Edge-case suite for `search_db.py` + a sweep of every extracted term. |
| `laravel/` | Drop-in port into the live Laravel search (`HomeSearchResult`). See [Laravel integration](#laravel-integration). |
| `process_profile.py` | LLM stage: crawled facts → structured profile. Provider-agnostic. |
| `extract_profiles.py` | Website crawler (curl + regex), fact extraction, bucketing. |
| `facets.py` | Older in-memory search prototype. **Superseded by `search_db.py`** (kept for its question-ranking design: coverage weighting, intent priority). |
| `Data.csv` | 113 scraped companies (name, category, phone, address, website). |
| `profiles_extracted.json` | Stage-2 output: crawled facts per company. |
| `profiles_built.json` | Stage-3 output: 50 finished profiles. |
| `profile_output_sample.json` | Hand-built reference showing the target profile shape. |
| `BUILD_PLAN.md` | Phased plan + sequencing rationale. |
| `*.pdf`, `*.docx` | Source specs from the client (matching engine, decision-support, onboarding form). |

---

## Scoring engine (search_db.py)

From `B2B AI Features Guide.pdf` Step 5, restricted to what's computable today:

| Criterion | Weight | Computable now? |
|---|---|---|
| Product match | 40 | ✅ full-text |
| Product type | 10 | ✅ from products |
| Role (manufacturer/supplier) | 10 | ✅ from category |
| Location | 10 | ✅ from address (same city full, NCR half → suggested) |
| MOQ / Grade / Delivery / Trust / Response | 0 | ❌ need vendor onboarding |

Max score today is ~70/100; the rest light up automatically as onboarding fills declared
fields. Each result carries a ✓/⚠ explanation (PDF Step 6).

---

## Laravel integration

The live search (`HomeSearchResult`) matches a product/service name or `meta_keyword` with one
`LIKE '%query%'`, then **drops** every vendor outside the selected city or GPS radius (200 km
for products/services, 50 km for companies). The AI search keeps the same inputs but
**scores** them instead:

| | Before | After |
|---|---|---|
| Match | whole phrase, `LIKE '%pvc film%'` | every word, any order (`pvc` AND `film`) |
| City / GPS | hard filter, vendor hidden | scored: in city/radius = full, near miss = half, far = 0, still listed |
| Result order | database order | closest fit first, with a % match and a ✓/⚠ reason per criterion |
| Questions | none | delivery city (defaults to the session city), product type; re-rank, never filter |

Files, placed at the same paths in the Laravel app:

- `laravel/app/Support/VendorMatch.php`: scoring, a 1:1 port of `search_db.py`. Plain PHP.
- `laravel/HomeSearchResult.php`: replaces the controller method. The view gets the same
  variables as before (now ranked), plus `$matches`, `$refine` and `$req`.
- `laravel/resources/views/website/partials/ai-match-report.blade.php`: best match block with the
  questions. `@include` it in `home-search-result.blade.php`.
- `laravel/tests/Unit/VendorMatchTest.php`: same cases as `python3 search_db.py test`.
- `laravel/tests/Feature/HomeSearchTest.php`: the controller + partial end to end on real data
  (read-only; run against a DB loaded with the live dump).

Tests: `python3 -m unittest test_search` (47 edge cases + a sweep of every extracted term) and
`php artisan test --filter 'VendorMatch|HomeSearch'` in the Laravel app.

Checked against the live database dump (Aug 2026: 34 vendors, 45 products, 47 services):

- No manufacturer/supplier field on `vendors` (`type` = Product/Service, `com_type` = legal form),
  so Laravel skips that question until a business-type column exists (see `matchRow()`).
- `vendors.city` is free text ("DELHI", "Bawana, Delhi", "GAUTAM BUDDHA NAGAR"). City matching
  checks whole-word containment both ways plus a small alias list, so "New Delhi" finds 19 vendors
  instead of 1, and "Rewa" does not match "Rewari".
- Only 9 of 34 vendors have lat/lon, so GPS scoring mostly falls back to the city.

## Known limitations (honest state)

- **Recall is capped by metadata coverage.** Only 50 of 113 companies have products; the 37
  with no website and 20 down/blocked/thin stay skeletons. Product-term search reaches only
  the enriched set.
- **Categories are noisy** — the LLM classifies against free-text candidates and mis-bins
  (e.g. woodworking → "industrial equipment"). Fix: feed the real Category→Sub→Child taxonomy.
- **Half the scoring rubric is stubbed** — declared fields (MOQ, grade, delivery, trust)
  don't exist until vendor onboarding.
- **Prototype, not production.** This is Python-in-memory; the real build is Laravel + MySQL
  (`FULLTEXT` + `GROUP BY` map 1:1 from `search_db.py`).

## Next steps

1. Vendor onboarding form (declared fields) — unlocks the other 50 scoring points.
2. Real category taxonomy — sharpens classification.
3. Port search to MySQL `FULLTEXT` + `GROUP BY` in Laravel.
4. Recover blocked/thin sites with a headless crawler (crawl4ai); find missing sites (DDG).
