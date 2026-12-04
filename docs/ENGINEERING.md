# MR Guide AI Search: Engineering Guide

How the AI sourcing search works, end to end: architecture, data flow, request sequence,
database, scoring rules, contracts, decisions, testing and rollout. For setup and commands, see
the [README](../README.md).

**Contents**

1. [System overview](#1-system-overview)
2. [Architecture](#2-architecture)
3. [Data flow](#3-data-flow)
4. [Sequence diagrams](#4-sequence-diagrams)
5. [Search flow and location scoring](#5-search-flow-and-location-scoring)
6. [Database](#6-database)
7. [Scoring specification](#7-scoring-specification)
8. [Interfaces and contracts](#8-interfaces-and-contracts)
9. [Design decisions](#9-design-decisions)
10. [Testing](#10-testing)
11. [Security and privacy](#11-security-and-privacy)
12. [Limits and scaling](#12-limits-and-scaling)
13. [Rollout and rollback](#13-rollout-and-rollback)
14. [Open issues and roadmap](#14-open-issues-and-roadmap)

---

## 1. System overview

The repo has two parts that share one set of scoring rules.

| Part | What it is | Runs where |
|---|---|---|
| **Offline pipeline** (Python) | Crawls vendor websites, has an LLM write structured profiles, and searches them in an in-memory SQLite database. Used to seed data and to prototype and test the search rules. | A developer's machine |
| **Live search** (`laravel/`) | A replacement for `HomeSearchResult()` in the production Laravel app, plus a scoring class, a view partial and tests. | The MR Guide Laravel app on MariaDB |

Two rules shape everything:

- **Score, don't filter.** The buyer's answers (city, product type) rank vendors. They never hide
  one. A vendor in the wrong city is still listed, lower down, with the reason shown.
- **AI writes prose; vendors declare facts.** The LLM writes descriptions and picks products
  from crawled text. It never produces MOQ, grade, delivery time or certifications; those stay
  empty until the vendor enters them. The code enforces this after every LLM call.

The Python `search_db.py` and PHP `VendorMatch.php` implement the same rules and are tested
with the same cases. A rule change belongs in both.

---

## 2. Architecture

```mermaid
flowchart LR
    subgraph offline["Offline pipeline (Python, stdlib only)"]
        csv["Data.csv<br/>113 companies"] --> ext["extract_profiles.py<br/>curl + regex"]
        ext --> pe[("profiles_extracted.json")]
        pe --> proc["process_profile.py"]
        proc <-->|"OpenAI-compatible API"| llm["LLM<br/>Ollama / Groq / DeepSeek / HF"]
        proc --> pb[("profiles_built.json")]
        csv --> sdb["search_db.py<br/>SQLite FTS5 + scoring"]
        pe --> sdb
        pb --> sdb
    end

    subgraph live["Live app (Laravel + MariaDB)"]
        browser["Buyer's browser"] -->|"GET search"| ctl["HomeSearchResult()<br/>controller"]
        ctl -->|"Eloquent: LIKE per word"| db[("MariaDB<br/>vendors, products,<br/>services, cities")]
        ctl --> vm["VendorMatch<br/>score, rank, questions"]
        ctl --> view["home-search-result.blade.php<br/>+ ai-match-report partial"]
        view --> browser
        session[("Session<br/>selected_city, user_lat, user_lon")] --> ctl
    end

    sdb -. "same rules, ported 1:1" .- vm
```

| Component | Responsibility | File |
|---|---|---|
| Crawler | Fetch each site; extract title, meta tags, headings, emails; parse the address; label each site ok, down, blocked or thin | [extract_profiles.py](../extract_profiles.py) |
| Profile builder | One LLM call per company; strips facts only the vendor can supply; caps meta length | [process_profile.py](../process_profile.py) |
| Prototype search | FTS5 index, question options, scoring, command-line flow | [search_db.py](../search_db.py) |
| Shared field helpers | Role, area and sub-type tokens from raw fields | [facets.py](../facets.py) |
| Live controller | Retrieval, the buyer's requirement, ranking, view variables | [laravel/HomeSearchResult.php](../laravel/HomeSearchResult.php) |
| Scoring class | Pure PHP: word splitting, city matching, distance, score, rank, question options | [laravel/app/Support/VendorMatch.php](../laravel/app/Support/VendorMatch.php) |
| Match report | Top 5 vendors, reasons, refine form | [ai-match-report.blade.php](../laravel/resources/views/website/partials/ai-match-report.blade.php) |

**Where AI is used, and where it isn't.** An LLM runs only offline in `process_profile.py`,
to write profile text. The live search makes **no** model calls: retrieval, scoring,
questions and explanations are deterministic code, so results are repeatable, free and fast.

---

## 3. Data flow

### Offline: CSV to searchable profiles

```mermaid
flowchart TD
    A["Data.csv<br/>Name, Category, Phone, Address, WebSite"] --> B{"Website usable?"}
    B -->|"none / Facebook / IndiaMART"| S1["Skeleton only<br/>(name, category, address)"]
    B -->|"real site"| C["curl fetch"]
    C --> D{"Fetched?"}
    D -->|"no"| S2["down"]
    D -->|"yes"| E["extract(): title, meta, headings,<br/>emails, first 1,500 chars of text"]
    E --> F{"usable()?<br/>not blocked, and enough text"}
    F -->|"no"| S3["blocked / thin: skipped,<br/>never profiled from the name alone"]
    F -->|"yes"| G["LLM: description, products, keywords,<br/>SEO title and meta, FAQs, category"]
    G --> H["Enforce the boundary:<br/>drop moq, grade, delivery_lead_days,<br/>certifications, gstin; cap meta at 160"]
    H --> I[("profiles_built.json<br/>50 profiles")]
    S1 --> J["search_db.build()"]
    I --> J
    E --> J
    J --> K[("SQLite in memory:<br/>companies, fts, tok")]
```

Numbers from the last run: 113 companies, 71 with a real website, 62 fetched, 50 profiles built.
The rest stay as skeleton profiles until the vendor claims theirs or a headless crawler is added.

### Online: one search request

```mermaid
flowchart LR
    q["query + search_type<br/>+ delivery_city, product_type"] --> t["terms()<br/>'PVC film!' becomes pvc, film"]
    s["session: selected_city,<br/>user_lat, user_lon"] --> r["requirement ($req)"]
    q --> r
    t --> ret["Retrieve: every word in<br/>name or meta_keyword"]
    ret --> g["Group items by vendor<br/>(matchRow)"]
    g --> sc["score() per vendor:<br/>product, type, location"]
    r --> sc
    sc --> rk["rank(): match %,<br/>closest first"]
    rk --> v["View: $matches (top 5 shown),<br/>$products / $services / $companies<br/>in the same vendor order,<br/>$refine options"]
```

---

## 4. Sequence diagrams

### Live search with the refine loop

```mermaid
sequenceDiagram
    autonumber
    actor Buyer
    participant B as Browser
    participant C as HomeSearchResult
    participant S as Session
    participant DB as MariaDB
    participant VM as VendorMatch
    participant V as Blade views

    Buyer->>B: types "pvc film", picks Products/Services
    B->>C: GET search ?query=pvc film&search_type=products_services
    C->>VM: terms("pvc film")
    VM-->>C: ["pvc", "film"]
    alt no usable words (blank, "%", "!!!")
        C-->>B: redirect back
    end
    C->>S: selected_city, user_lat, user_lon
    S-->>C: "Delhi", 28.61, 77.21
    Note over C: delivery city = request value, else session city.<br/>GPS is kept only when delivery city = session city.
    C->>DB: services + vendor WHERE each word LIKE in name or meta_keyword
    C->>DB: products + vendor, same condition
    DB-->>C: matching items with their vendors
    C->>C: group by vendor (matchRow)
    C->>VM: rank(rows, req)
    VM->>VM: score each vendor (product, type, location)
    VM-->>C: [{pct, score, row}] closest first
    C->>VM: typeOptions(rows)
    VM-->>C: {token: vendor count}
    C->>DB: categories (banner), distinct city names
    C->>V: products, services, companies (reordered), matches, refine, req, cities
    V-->>B: match report (top 5 + reasons + refine form) and the existing lists
    Buyer->>B: sets delivery city "Sonipat", type "rigid"
    B->>C: GET search ?query=pvc film&delivery_city=Sonipat&product_type=rigid
    Note over C,VM: Same path. City now = Sonipat and GPS is dropped.<br/>Vendors are re-ranked, never removed.
    C->>V: re-ranked results
    V-->>B: updated report
```

### Offline profile build

```mermaid
sequenceDiagram
    autonumber
    participant Dev as Developer
    participant X as extract_profiles.py
    participant Web as Vendor website
    participant P as process_profile.py
    participant L as LLM endpoint

    Dev->>X: python3 extract_profiles.py
    loop each row with a real website
        X->>Web: curl -sL (15 s timeout)
        Web-->>X: HTML, or nothing
        X->>X: extract(), parse_address(), label the site
    end
    X-->>Dev: profiles_extracted.json
    Dev->>P: python3 process_profile.py (LLM_* env set)
    P->>L: GET /models (preflight, 5 s)
    alt unreachable or no key
        P-->>Dev: exit with the fix to apply
    end
    loop each usable record
        P->>L: POST /chat/completions (facts + category candidates + schema)
        alt 429 / 503
            L-->>P: retry-after
            P->>P: back off (at most 30 s), up to 5 retries
        end
        L-->>P: JSON, possibly wrapped in prose
        P->>P: parse_json, add crawled fields, drop declared fields, cap meta
    end
    P-->>Dev: profiles_built.json
```

---

## 5. Search flow and location scoring

### Controller branches

```mermaid
flowchart TD
    A["Request"] --> B{"terms(query) empty?"}
    B -->|"yes"| R["redirect back"]
    B -->|"no"| C["Build $req from request + session"]
    C --> D{"search_type"}
    D -->|"products_services"| E["Retrieve services + products<br/>(each word in name or meta_keyword,<br/>must have a vendor)"]
    E --> F["Group by vendor, rank,<br/>typeOptions"]
    D -->|"company"| G["Retrieve vendors: each word in company_name<br/>and sub_cat_child_id not null / '' / '[]'"]
    G --> H["rank (no product questions)"]
    D -->|"anything else"| I["Empty lists, no report"]
    F --> J["Reorder lists by vendor rank"]
    H --> J
    I --> J
    J --> K["Render view"]
```

### Location decision (`location()` in both languages)

```mermaid
flowchart TD
    A["Buyer gave a city or GPS?"] -->|"neither"| Z["No location criterion"]
    A -->|"yes"| B{"City given?"}
    B -->|"yes"| C{"sameCity(vendor.city, city)?"}
    C -->|"yes"| F1["10 pts: ✓ in {vendor city}"]
    C -->|"no"| D{"GPS known, vendor has coordinates,<br/>and distance within radius?"}
    D -->|"yes"| H1["5 pts: ⚠ in {vendor city}, not {city}"]
    D -->|"no"| Z1["0 pts: ⚠ in {vendor city}, not {city}"]
    B -->|"no, GPS only"| E{"Vendor has coordinates?"}
    E -->|"no"| H2["5 pts: ⚠ location not listed"]
    E -->|"yes"| G{"Distance d"}
    G -->|"d within radius"| F2["10 pts: ✓ d km away"]
    G -->|"within 2x radius"| H3["5 pts: ⚠ d km away"]
    G -->|"beyond"| Z2["0 pts: ⚠ d km away"]
```

The radius is 200 km for products/services and 50 km for company search: the radii the old
hard filter used, now only defining "near". Distance uses the same spherical formula as the
old SQL (`6371 * ACOS(...)`), with the cosine clamped to [-1, 1] so identical points give 0,
not NaN.

---

## 6. Database

### Live tables the search uses (MariaDB)

```mermaid
erDiagram
    vendors ||--o{ products : "vendor_id"
    vendors ||--o{ products_new : "vendor_id"
    vendors ||--o{ services : "vendor_id"
    vendors ||--o{ vendor_keywords : "vendor_id"
    categories ||--o{ categories : "parent_id"

    vendors {
        bigint id PK
        varchar company_name "company search: each word LIKE"
        varchar sub_cat_child_id "company search needs it set; one id or a JSON list"
        varchar city "free text; location scoring"
        decimal latitude "GPS scoring; set for 9 of 34"
        decimal longitude
        varchar type "Product or Service (not a role)"
        varchar com_type "legal form (not a role)"
        tinyint company_status "1 for 7 of 34; not used by search"
        varchar pincode "set for 24 of 34; not used yet"
    }
    products {
        bigint id PK
        bigint vendor_id FK
        varchar name "each word LIKE"
        longtext meta_keyword "each word LIKE"
        longtext addon_fields "JSON specs; not used yet"
        tinyint status "not used by search"
    }
    products_new {
        bigint id PK
        bigint vendor_id FK
        varchar name
        longtext meta_keyword
        longtext addon_fields
    }
    services {
        bigint id PK
        bigint vendor_id FK
        varchar name "each word LIKE"
        longtext meta_keyword "each word LIKE"
        tinyint status "not used by search"
    }
    vendor_keywords {
        bigint id PK
        bigint vendor_id FK
        varchar keyword "not searched yet"
    }
    categories {
        bigint id PK
        bigint parent_id FK
        text name
        tinyint on_banner "results page menu"
    }
    cities {
        int id PK
        varchar name "delivery-city suggestions (618 distinct)"
        varchar city
        int pincode
        varchar state
    }
```

**Columns read per search**

| Table | Columns | Used for |
|---|---|---|
| `products`, `services` | `name`, `meta_keyword`, `vendor_id` | Retrieval (each word must appear) and product-type options |
| `vendors` | `id`, `company_name`, `city`, `latitude`, `longitude`, `sub_cat_child_id` | Grouping, company search, location scoring |
| `cities` | `name` (distinct) | Delivery-city suggestions |
| `categories` | `parent_id`, `on_banner`, children | Results page menu (unchanged) |

No schema change is needed: the integration adds no tables, columns or indexes.

**Live data profile** (dump of Aug 2026)

| Fact | Value | Consequence |
|---|---|---|
| Vendors / products / products_new / services | 34 / 45 / 96 / 47 | Small catalog; per-word LIKE is fine |
| `products` and `products_new` overlap | 44 rows; `products_new` is newer (to Aug 18) | Check which table `Product` maps to. `products_new` has 52 more products. |
| Vendors with coordinates | 9 of 34 | GPS-only buyers mostly see "location not listed" |
| Vendors with `company_status = 1` | 7 of 34 | Search ignores status; filtering would hide 27 vendors |
| `vendors.city` | Free text: "DELHI", "Bawana, Delhi", "GAUTAM BUDDHA NAGAR" | Whole-word matching plus aliases (section 7) |
| Manufacturer / supplier field | None (`type` = Product/Service, `com_type` = legal form) | Role question disabled in Laravel |
| `addon_fields` JSON | Filled on 61 of 96 `products_new` rows; keys and values are free text | Candidate for product-specific questions later |
| Test data | Rows like "TEst", "Product3", `{"ko":"kojo"}` | Appear in live results; clean up |

### Prototype schema (SQLite, in memory, built by `search_db.build()`)

| Table | Columns | Notes |
|---|---|---|
| `companies` | `id, name, category, role, area, city, products` | `role` from category text (`facets.role_of`); `city` is Delhi or an NCR city |
| `fts` | FTS5 over `name, blob` | `blob` = category + LLM products + keywords + crawled headings and meta keywords; ranked with `bm25()` |
| `tok` | `cid, token` | Product sub-type words for the "Any specific type?" question |

---

## 7. Scoring specification

Weights follow the *B2B AI Features Guide* (Step 5), limited to what can be computed today:

| Criterion | Points | When it applies | Full points when |
|---|---|---|---|
| Product | 40 | Always (the vendor matched the search) | Always |
| Type | 10 | Buyer picked a product type | The type word appears in the vendor's matched item names (any case) |
| Role | 10 | Buyer picked manufacturer/supplier (**prototype only**) | Vendor's role contains it ("Manufacturer & Supplier" matches both) |
| Location | 10 | Buyer has a city or GPS | See section 5: full, half or 0 |
| MOQ, grade, delivery, trust, response | 0 | Not yet: needs vendor-declared data | Nothing to compare yet |

**Match %** = points earned ÷ points possible *for the criteria that apply*, rounded. A vendor
that matches everything the buyer asked is 100%, even though MOQ and grade aren't scored yet.
All vendors in one search share the same criteria, so ordering by % is ordering by points.

**Ordering.** Highest % first; ties keep retrieval order (FTS5 bm25 in the prototype, database
order in Laravel; both sorts are stable). The existing product/service/company lists follow
the ranked vendor order, so one vendor's items stay together.

**City matching.** `sameCity(a, b)`: lowercase, trim, apply aliases (`new delhi` becomes `delhi`,
`gautam buddha nagar` becomes `noida`, `gurgaon` becomes `gurugram`), then true if either contains the other
**as whole words**. So "New Delhi" matches "SOUTH EAST DELHI" and "Bawana, Delhi" (19 of 34
live vendors, against 1 under the old `LIKE`), while "Rewa" does not match "Rewari". Empty never
matches.

**"Outside your area" count.** Vendors whose location scored below full, *excluding*
"location not listed", which is unknown rather than far.

**Question options.** Product type: words (4+ letters, stop-words removed) from matched item
names that are held by at least 2 vendors but not all of them, so every option splits the list. Top 5,
shown only when at least 2 exist.

**Worked example.** A buyer in New Delhi searches "pvc film". Both PVC vendors are outside Delhi:

| Vendor city | Product | Location | Match |
|---|---|---|---|
| SONIPAT | 40 | 0: ⚠ in SONIPAT, not New Delhi | 40/50 = **80%** |
| Vaghdhara, Dadra | 40 | 0: ⚠ in Vaghdhara, Dadra, not New Delhi | **80%** |

The old search showed nothing for this buyer.

---

## 8. Interfaces and contracts

### HTTP (`HomeSearchResult`)

| Input | Source | Values | Notes |
|---|---|---|---|
| `query` | Request | Free text | Split into letter/digit words; none left means redirect back |
| `search_type` | Request | `products_services`, `company` | Anything else renders empty |
| `delivery_city` | Request | Free text | Blank falls back to the session city |
| `product_type` | Request | A token from `$refine['type']` | Scored with a case-insensitive substring match |
| `selected_city` | Session | Free text | Default delivery city |
| `user_lat`, `user_lon` | Session | Numbers | Used only while delivery city = session city |

The refine form is a `GET` to the current URL. If the search route is POST-only, switch the
form to `POST` and add `@csrf`.

### View variables

| Variable | Type | Status |
|---|---|---|
| `$products`, `$services` | Eloquent collections | Unchanged type; now all matches, in vendor rank order |
| `$companies` | Eloquent collection | Same |
| `$query`, `$type`, `$categories`, `$cities` | As before | Unchanged |
| `$matches` | `list<{pct:int, score:array<criterion,[points, reason]>, row:array}>` | New |
| `$refine` | `['type' => array<token, vendor count>]` | New |
| `$req` | `['product', 'search_type', 'city'?, 'gps'?, 'type'?]` | New |

### `VendorMatch` (pure PHP, no framework)

| Method | Contract |
|---|---|
| `terms(string): list<string>` | Lowercase letter/digit runs; safe inside `LIKE '%…%'` |
| `sameCity(string, string): bool` | Section 7 |
| `km(array, array): float` | Great-circle km, never NaN |
| `location(req, row): [int, string]` | Section 5 |
| `score(row, req): array<criterion, [int, string]>` | Only criteria the buyer gave, plus product |
| `rank(rows, req): list` | Scored, sorted, stable, nothing dropped |
| `outside(matches): int` | Count below full location, excluding unknown |
| `typeOptions(rows): array<token, int>` | Splitting product words, top 5 |
| `roleMenu(rows)` | Kept for when a business-type field exists; not called today |

Row shape (from `matchRow()`): `['vendor' => Vendor, 'city', 'lat', 'lon', 'products']`.

---

## 9. Design decisions

| # | Decision | Why | Revisit when |
|---|---|---|---|
| D1 | **Score location, don't filter** | The old filter hid every vendor outside the city or radius, so buyers saw nothing when stock was elsewhere. Near misses with the reason shown are the product's point (matching spec: "Noida and Faridabad would add 14 suppliers"). | Never; it's the core behavior |
| D2 | **No LLM in the live request path** | Deterministic, free, fast, explainable: the reasons are the score breakdown, so no second AI call is needed to explain a match | A chat-style assistant is built |
| D3 | **AI never supplies facts only vendors know** | An invented MOQ or grade would feed straight into scoring. Enforced in code after every LLM call, not just in the prompt. | Never |
| D4 | **Per-word `LIKE` instead of `FULLTEXT`** | Works on the existing schema with no migration; fine at ~100 items. Fixes the phrase-only miss ("plastic machine": 0 found before, 4 now). | Catalog passes ~50k rows, or ties need relevance ordering: add `FULLTEXT(name, meta_keyword)` + `MATCH() AGAINST()` |
| D5 | **GPS dropped when the delivery city differs** | GPS is where the buyer is, not where the goods go | Delivery addresses get coordinates |
| D6 | **Role question disabled in Laravel** | No field holds manufacturer/supplier. Guessing from the "about" text gave one vendor six roles. | A business-type column exists: map it in `matchRow()`, add `roleMenu()` to `$refine` |
| D7 | **Whole-word city matching plus aliases** | Free-text cities. Plain substrings matched "Rewa" to "Rewari". | Cities are normalised from the pincode on save |
| D8 | **Lists follow vendor rank, not %** | Sorting by % interleaved tied vendors' items and disagreed with the match block | — |
| D9 | **Scoring in a plain PHP class** | Testable without booting Laravel; a 1:1 mirror of the Python spec | — |
| D10 | **Quantity and delivery-timing questions removed** | Nothing used the answers yet, and delivery timing isn't ours to define | The Send Inquiry step needs them |

---

## 10. Testing

| Suite | Command | Covers | Last result |
|---|---|---|---|
| Python edge cases | `python3 -m unittest test_search` | Word splitting, hostile FTS input, city matching, distance cut-offs, scoring, questions, interactive terminal flow via piped input | 47/47 pass |
| Extracted-data sweep | Part of `test_search` | Every extracted product/keyword (424) under 5 buyer setups: never drops, sorted, 0–100%, reason format | 0 searches with no result; 254/254 products find their own company |
| Prototype smoke check | `python3 search_db.py test` (and each script's `test`) | Quick asserts | Pass |
| PHP unit | `php artisan test --filter VendorMatchTest` | Same cases as Python | Pass |
| Laravel feature | `php artisan test --filter HomeSearchTest` | Controller + partial end to end: redirects, word order, city/GPS/delivery-city rules, type ranking, company search, escaping, hostile input, form rendering, list order | 25/25 on `products` (9,489 assertions) and `products_new` (15,055) |
| Live-data sweep | Part of `HomeSearchTest` | Every live product/service searched by its name and keywords, with and without a city | 916 + 1,468 searches; each finds its own item |

**Running the feature test on real data.** It only reads, and uses no `RefreshDatabase`. Point
the test environment at a database loaded with a copy of production data, never production
itself. It was validated in a throwaway Laravel app on SQLite loaded from the dump.

**Invariants every search must hold** (asserted in `assertContract`): `$matches` sorted by %
descending; % between 0 and 100; one entry per vendor; product and service lists follow match
order; every type option splits the set.

---

## 11. Security and privacy

- **SQL injection.** All queries go through Eloquent bindings; `terms()` keeps only letters and
  digits, so `%` and `_` can't widen a `LIKE`. Tested with `' OR 1=1 --` and `DROP TABLE` input.
- **XSS.** Every reason string contains buyer input (query, city, type) and is rendered with
  `{{ }}` (escaped). Tested with `<img src=x onerror=…>` in each parameter.
- **FTS injection (prototype).** Buyer text is reduced to `word*` terms, so FTS5 operators
  (`NEAR`, `"`, `:`) can't form syntax.
- **Personal data.** The production dump contains phone numbers, emails and PAN/Aadhaar fields.
  `*.sql` is git-ignored; never commit a dump. This repo is **public**: keep client production
  code and data out of it.
- **Secrets.** LLM keys live in `.env` (git-ignored); `.env.example` has placeholders only.

---

## 12. Limits and scaling

| Area | Current ceiling | Upgrade path |
|---|---|---|
| Retrieval | Per-word `LIKE` is a full scan of `products`/`services` | `FULLTEXT` index + `MATCH()` beyond ~50k rows (D4) |
| Result size | No limit: every match is loaded and scored in PHP | Add a limit once pages get long; order in SQL by city match first so nearby vendors aren't cut |
| City list | 618 `<option>`s in every results page (~30 KB) | Autocomplete endpoint if page weight matters |
| Coordinates | 9 of 34 vendors | Geocode from pincode on vendor save |
| Aliases | Hand-written list of 3 | Normalise the city from the pincode (the `cities` table has pincode, name, state) |
| Crawl | curl + regex; JS-rendered sites come back thin | Headless crawler (e.g. crawl4ai) for blocked/thin sites |

---

## 13. Rollout and rollback

**Rollout**

1. Copy `laravel/app/Support/VendorMatch.php` and the partial into the app at the same paths.
2. Replace `HomeSearchResult()` with the two methods in `laravel/HomeSearchResult.php` and add
   `use App\Support\VendorMatch;`.
3. `@include('website.partials.ai-match-report')` in `home-search-result.blade.php`, above the
   existing lists, and style `.ai-match-report`, `.ai-refine` and `.ai-match`.
4. Confirm the search route accepts `GET` (or switch the form, section 8) and which table `Product` maps to.
5. Copy the two tests and run them against a staging database with production-like data.
6. Deploy. No migration, no config, no new dependency.

**Rollback.** Restore the old `HomeSearchResult()` and remove the `@include`. Nothing else
changed: no schema, no data.

**What to watch after release**

- zero-result searches (should drop for multi-word queries);
- the share of searches where the top match is outside the buyer's city;
- how often buyers use the refine form.

---

## 14. Open issues and roadmap

| Priority | Item | Owner decision needed |
|---|---|---|
| High | Which table `Product` uses (`products` or `products_new`) | Yes |
| High | Remove test data from production ("TEst", duplicate vendors, junk `addon_fields`) | Yes |
| Medium | Business-type field on the vendor form, to re-enable the manufacturer/supplier question (D6) | Yes |
| Medium | Should inactive vendors (`company_status = 0`, 27 of 34) appear in search? | Yes |
| Medium | Search `vendor_keywords` (the vendor's own keyword list, 31 vendors) | No |
| Medium | Normalise `vendors.city` and geocode from pincode | No |
| Later | Product-specific questions from `addon_fields` once the labels are consistent | Yes |
| Later | Vendor onboarding for declared fields (MOQ, grade, delivery, trust), which unlocks the remaining scoring points | Yes |
| Later | Send Inquiry flow (bring back the quantity question) | Yes |
