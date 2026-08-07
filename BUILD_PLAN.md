# MR Guide — Profile Building Plan

Profile is the gate. The matching engine (B2B AI Features Guide) and decision-support
(matching docks) both score against vendor data that **must exist before they can run**.
This plan builds that data, in the order that de-risks it.

## The one idea that drives everything

Vendor fields are two kinds:

- **Discoverable** — exist in the world, findable by crawl: name, address, phone, website,
  products, description, category. AI is good here.
- **Declared** — exist only in the vendor's head, findable by *asking*: MOQ, grade, delivery
  lead time, capacity, certifications. No crawl finds these.

The scoring engine's 100 points break down as:

| Score field   | Points | Kind         | Source |
|---------------|--------|--------------|--------|
| Product Match | 40     | discoverable | category classification |
| Grade Match   | 20     | **declared** | vendor, Phase 4 |
| Location      | 10     | discoverable | address parse |
| MOQ Match     | 10     | **declared** | vendor, Phase 4 |
| Delivery      | 10     | **declared** | vendor, Phase 4 |
| Trust Score   | 5      | verification | GST/MSME, Phase 4 |
| Response Rate | 5      | platform     | earned after go-live |

**40 points are declared and have no field today.** Everything below exists to capture them
safely. Rule, no exceptions: **AI generates prose; humans declare facts.** A blank MOQ is safe;
an AI-invented MOQ is a lie with a percentage next to it.

## Schema (minimum that makes the scoring query run)

```
profiles
  id, company_name, phone, website, description_draft, description_published
  pincode, city, state, country, address_line, locality, landmark
  category_id            -- FK to existing Category > Sub > Child taxonomy
  gstin, pan             -- pan is derivable from gstin[2:12], do not ask twice
  logo, company_image
  status                 -- skeleton | claimed | verified
  claimed_at, verified_at
  UNIQUE(phone, pincode) -- dedupe key; see Phase 1

vendor_products
  id, profile_id, child_category_id
  attributes JSON        -- {grade, thickness, width, moq, delivery_days, ...}
                         -- which keys exist is driven by child_category_id

product_intelligence      -- the "Product Intelligence Database" from matching docks
  child_category_id, question_set JSON
                         -- drives BOTH the buyer popup AND the vendor declared-field form
```

One taxonomy (Child Category) keys both sides. The buyer is asked the same questions the
vendor declared against, so `WHERE grade='Pharma'` has something real to read and the
"92% match" measures something.

## Phases

### Phase 1 — Schema + dedupe key
Ship the tables above. Dedupe on `UNIQUE(phone, pincode)`, **not** fuzzy name matching.
Proof: all 17 duplicates in Data.csv had identical phone numbers; names are the unreliable
key ("Raj Industries" legitimately appears twice). Phone is the natural B2B identity in India.

### Phase 2 — CSV skeleton import
Seed 113 profiles from the cleaned Data.csv. Maps: Name→company_name, WebSite→website,
Phone→phone, Address→parse into pincode/city/state/locality. Category is free text, leave it
for Phase 3 classification. Yields skeleton profiles; **78% (88/113) have a website** for
Phase 3, the other 25 stay bare until a vendor claims them.

### Phase 3 — Crawl + AI auto-fill (prose only)
`Google Maps → website crawl → AI extract → AI rewrite → dedupe → SEO URL → publish`.
Guardrails:
- AI writes **description only**. Not FAQs that answer "what is your MOQ" (it will invent the
  number and feed it straight into scoring). Not MOQ/grade/delivery. Ever.
- SEO title/meta are **templates**, not an AI call: `{Child Category} Manufacturer in {City}
  | {Company Name}`. Deterministic, free, zero latency.
- AI's real job here is **category classification** — map messy crawl text onto the existing
  Child Category taxonomy. Highest-value AI use in the whole pipeline; also kills the
  free-text keyword problem ("P.V.C. Films" vs "pvc filim").

### Phase 4 — Vendor verify + declared fields (the payoff)
Resolves the contradiction between "final approval vendor ke paas ho" and "Auto Publish":

- **Auto-publish the factual skeleton** (name, address, phone, category) — that's what every
  directory does, it's fine, and it's the SEO surface.
- **Hold AI-written prose + FAQs in draft** until the vendor claims the profile. Do not ship
  fiction in a real company's voice before they've seen it.
- On claim (WhatsApp/email link), vendor: verifies facts, uploads GST + logo + certificates,
  and **declares the missing 40 points**. Which fields appear is driven by
  `product_intelligence.question_set` for their Child Category — PVC Film vendor gets
  grade/thickness; Injection Moulding vendor gets tonnage/power.
- GST validates against the government API — real Trust Score input, unlike any AI assertion.
  PAN comes free from the GSTIN.

Step 3 stops being "confirm what AI wrote" and becomes "tell us the 5 things AI can't know" —
asked at the one moment the vendor is logged in and motivated by leads.

### Phase 5 — Matching engine reads declared fields
Only now does the scoring query return real rows. Keep the 40/20/10/10/10/5/5 weights in
**config, not code** — they're invented defaults, tune them once real inquiries show what
buyers accept.

## What NOT to build
- No fuzzy-name dedupe service — one UNIQUE index does it.
- No AI for SEO title/meta — templates.
- No PAN field separate from GST — derive it.
- No FAQ auto-generation for spec/commercial questions — it hallucinates scored fields.
- No second AI call to "explain" the match — the explanation is the score breakdown rendered
  as checkmarks; you already know why each vendor scored what it did.
```
```
