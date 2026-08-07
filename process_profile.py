"""Stage 2: turn extracted website facts into a structured profile via an LLM.

Provider-agnostic. Reads any OpenAI-compatible endpoint from env, so DeepSeek /
HF Inference Providers / Ollama / Groq / Together are all one config line:

  # HF Inference Providers (Qwen2.5-7B) — the "from HuggingFace" path
  export LLM_BASE_URL=https://router.huggingface.co/v1
  export LLM_KEY=hf_xxx
  export LLM_MODEL=Qwen/Qwen2.5-7B-Instruct

  # Local + free (same model via Ollama)
  export LLM_BASE_URL=http://localhost:11434/v1
  export LLM_KEY=ollama
  export LLM_MODEL=qwen2.5:7b

  # DeepSeek
  export LLM_BASE_URL=https://api.deepseek.com
  export LLM_KEY=sk-xxx
  export LLM_MODEL=deepseek-chat

Hard rule (BUILD_PLAN.md): the model only sees crawled facts and only writes prose +
picks a category. It never invents MOQ / grade / delivery — those stay null for the
vendor to declare. A model that fabricates them is a lie with a % next to it.

Usage:
  python3 process_profile.py            # profiles_extracted.json -> profiles_built.json
  python3 process_profile.py test       # offline self-check, no API call
"""
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request

SYSTEM = """You write B2B supplier profiles for an Indian industrial directory.
You are given ONLY facts crawled from the company's own website. Use nothing else.

Rules:
- Ground every sentence in the provided facts. Do not invent products, brands, years, or claims.
- NEVER state a minimum order quantity, price, material grade, delivery time, or certification
  unless it appears verbatim in the facts. If absent, leave the field null. These are declared
  by the vendor later, not guessed.
- Neutral directory voice. NO superlatives or ranking claims ("leading", "best", "trusted",
  "distinguished", "Top 10", "committed to...") — state what the company does, not how good it is.
- Pick category ONLY from the candidate list provided. If none fit, use null.
- Write exactly 3-4 FAQs. Give 6-10 focused keywords (not a copy of every product).
- Output ONE JSON object, no prose around it, matching the requested schema exactly."""

SCHEMA_HINT = {
    "category_classified": "one string from candidates, or null",
    "products": ["short product names, from facts"],
    "keywords": ["search keywords, from facts"],
    "seo_title": "<= 60 chars, '<Category> in <City> | <Company>'",
    "meta_description": "<= 160 chars, factual",
    "description": "2-4 sentence business description, factual",
    "faqs": [{"q": "question", "a": "answer, factual — no MOQ/price/delivery"}],
}

# Fields the model must never populate; enforced after the call regardless of what it returns.
DECLARED = ["moq", "grade", "delivery_lead_days", "certifications", "gstin"]


DEFAULT_BASE = "https://router.huggingface.co/v1"


def llm(messages, temperature=0.2, timeout=120, retries=5):
    """Minimal OpenAI-compatible chat call over stdlib — no SDK dependency.
    Retries on 429/503 (free-tier rate limits) with backoff so a batch rides through."""
    base = os.environ.get("LLM_BASE_URL", DEFAULT_BASE).rstrip("/")
    body = json.dumps({
        "model": os.environ.get("LLM_MODEL", "Qwen/Qwen2.5-7B-Instruct"),
        "messages": messages,
        "temperature": temperature,
    }).encode()
    for attempt in range(retries + 1):
        req = urllib.request.Request(
            f"{base}/chat/completions", data=body,
            headers={"Authorization": f"Bearer {os.environ.get('LLM_KEY', '')}",
                     "Content-Type": "application/json",
                     "User-Agent": "Mozilla/5.0"},  # HF's Cloudflare 403s the default urllib UA
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.load(r)["choices"][0]["message"]["content"]
        except urllib.error.HTTPError as e:
            if e.code in (429, 503) and attempt < retries:
                ra = e.headers.get("retry-after", "")
                wait = float(ra) if ra.replace(".", "", 1).isdigit() else 2 ** attempt
                time.sleep(min(wait, 30))
                continue
            raise RuntimeError(f"{e.code} from {base}: {e.read().decode('utf-8', 'ignore')[:200]}")


def preflight():
    """Fail fast with the fix, instead of hanging on every record when unconfigured."""
    base = os.environ.get("LLM_BASE_URL", DEFAULT_BASE)
    if not os.environ.get("LLM_KEY") and "localhost" not in base and "127.0.0.1" not in base:
        sys.exit(
            "No LLM configured. Set a provider first, e.g. local + free:\n"
            "  export LLM_BASE_URL=http://localhost:11434/v1 LLM_KEY=ollama LLM_MODEL=qwen2.5:7b\n"
            "(then `ollama serve` + `ollama pull qwen2.5:7b`), or set LLM_KEY for a hosted API."
        )
    try:  # cheap reachability probe so a dead endpoint fails in seconds, not 120s x N
        probe = urllib.request.Request(
            f"{base.rstrip('/')}/models",
            headers={"Authorization": f"Bearer {os.environ.get('LLM_KEY', '')}",
                     "User-Agent": "Mozilla/5.0"})  # some providers (Groq) 403 unauthenticated
        urllib.request.urlopen(probe, timeout=5)
    except Exception as e:
        sys.exit(f"LLM endpoint {base} unreachable: {e}. Is the provider up?")


def build_messages(record, candidates):
    e = record["extracted"]
    facts = {
        "company_name": record["company_name"],
        "city": record["city"],
        "scraped_category": record["scraped_category"],
        "meta_description": e.get("meta_description") or e.get("og_description"),
        "meta_keywords": e.get("meta_keywords"),
        "headings": e.get("headings"),
        "page_text": e.get("text_excerpt"),
    }
    user = (
        f"FACTS (from {record['website']}):\n{json.dumps(facts, ensure_ascii=False)}\n\n"
        f"CATEGORY CANDIDATES:\n{json.dumps(candidates, ensure_ascii=False)}\n\n"
        f"OUTPUT JSON SCHEMA:\n{json.dumps(SCHEMA_HINT, ensure_ascii=False)}"
    )
    return [{"role": "system", "content": SYSTEM}, {"role": "user", "content": user}]


def parse_json(text):
    """Pull the first {...} block; models sometimes wrap JSON in prose or ```."""
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        raise ValueError(f"no JSON in model output: {text[:200]}")
    return json.loads(m.group(0))


def process(record, candidates, call=llm):
    built = parse_json(call(build_messages(record, candidates)))
    # Carry over the deterministic fields the crawler already knew for certain.
    built.update({
        "company_name": record["company_name"],
        "phone": record["phone"],
        "website": record["website"],
        "email": (record["extracted"]["emails"] or [None])[0],
        "pincode": record["pincode"],
        "city": record["city"],
        "state": record["state"],
    })
    # Enforce the boundary no matter what the model did.
    built["declared_pending_vendor"] = {k: None for k in DECLARED}
    for k in DECLARED:
        built.pop(k, None)
    # Deterministic safety net: hard-cap meta at 160 chars on a word boundary.
    meta = built.get("meta_description", "") or ""
    if len(meta) > 160:
        built["meta_description"] = meta[:157].rsplit(" ", 1)[0] + "…"
    return built


def usable(e):
    """Enough crawled substance to ground a profile? Empty/JS-rendered pages have none —
    processing them makes the model invent a profile from the company name alone."""
    if not e or e.get("blocked"):
        return False
    return e.get("text_len", 0) >= 200 or bool(e.get("headings")) or bool(e.get("meta_description"))


def run():
    preflight()
    records = json.load(open("profiles_extracted.json"))
    candidates = sorted({r["scraped_category"] for r in records if r["scraped_category"]})
    out, skipped = [], 0
    for r in records:
        if not r.get("fetched") or not usable(r["extracted"]):
            skipped += 1
            continue
        try:
            out.append(process(r, candidates))
            print(f"  built  {r['company_name'][:45]}")
        except Exception as ex:
            print(f"  FAIL   {r['company_name'][:45]}: {ex}")
    json.dump(out, open("profiles_built.json", "w"), indent=2, ensure_ascii=False)
    print(f"\n{len(out)} profiles -> profiles_built.json ({skipped} skipped: down/blocked/thin)")


def test():
    # A model that misbehaves: wraps JSON in prose AND tries to invent an MOQ.
    def fake_call(messages):
        assert "NEVER state a minimum order" in messages[0]["content"]
        assert "Caple" in messages[1]["content"], "facts not in prompt"
        return ('Here you go:\n```json\n'
                '{"category_classified":"Woodworking Machinery Supplier",'
                '"products":["Panel Saws","Edge Banders"],'
                '"keywords":["panel saw"],'
                '"seo_title":"Woodworking Machinery in New Delhi | Caple",'
                '"meta_description":"Since 1974.",'
                '"description":"Caple supplies woodworking machinery since 1974.",'
                '"faqs":[{"q":"What?","a":"Machinery."}],'
                '"moq":"500 units"}\n```')  # <- model hallucinated MOQ; must be dropped

    rec = {
        "company_name": "Caple Industrial Solutions", "phone": "095994 87490",
        "website": "https://caple.in/", "pincode": "110034", "city": "New Delhi",
        "state": "Delhi", "scraped_category": "",
        "extracted": {"emails": ["web@caple.in"], "meta_description": "Since 1974.",
                      "og_description": "", "meta_keywords": "panel saw",
                      "headings": ["Woodworking machinery"], "text_excerpt": "Caple since 1974",
                      "blocked": False},
    }
    p = process(rec, ["Woodworking Machinery Supplier"], call=fake_call)
    assert p["description"].startswith("Caple"), p
    assert p["email"] == "web@caple.in", p
    assert "moq" not in p, "hallucinated MOQ leaked into profile!"
    assert p["declared_pending_vendor"] == {k: None for k in DECLARED}, p
    # empty-content pages must be skipped, not profiled from the name alone (Nutech bug)
    assert usable(rec["extracted"]) is True
    assert usable({"text_len": 0, "headings": [], "meta_description": "", "blocked": False}) is False
    assert usable({"text_len": 5000, "blocked": True}) is False

    # meta over 160 chars gets capped on a word boundary
    long_meta = ("Alliance Industrial Products supplies centrifugal pumps and spare parts "
                 "across India with installation and service " * 2)
    def meta_call(_m):
        return json.dumps({"meta_description": long_meta, "description": "x", "faqs": [], "keywords": []})
    q = process(rec, [], call=meta_call)
    assert len(q["meta_description"]) <= 160 and q["meta_description"].endswith("…"), q["meta_description"]
    print("ok")


if __name__ == "__main__":
    if sys.argv[1:2] == ["test"]:
        test()
    else:
        run()
