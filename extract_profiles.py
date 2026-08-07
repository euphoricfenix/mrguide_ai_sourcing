"""Crawl each company's website and extract the DISCOVERABLE facts for a profile.

Deterministic extraction only. No description writing, no MOQ/grade/delivery — those
are declared by the vendor (see BUILD_PLAN.md). This produces the raw material that a
single LLM call then turns into prose.

Usage:
  python3 extract_profiles.py            # all real-website rows -> profiles_extracted.json
  python3 extract_profiles.py --sample 5 # first 5, for a quick live check
  python3 extract_profiles.py test       # offline self-check
"""
import csv
import html
import json
import re
import subprocess
import sys
from urllib.parse import urlparse

SKIP_HOSTS = ("facebook.com", "google.com", "indiamart.com")  # not the company's own site


def classify(url):
    if not url.strip():
        return "none"
    host = urlparse(url).netloc.lower().replace("www.", "")
    return "skip" if any(s in host for s in SKIP_HOSTS) else "real"


def fetch(url):
    """curl is more robust than urllib for real-world sites (redirects, gzip, TLS)."""
    try:
        out = subprocess.run(
            ["curl", "-sL", "--compressed", "--max-time", "15", "-A",
             "Mozilla/5.0 (MRGuideBot)", url],
            capture_output=True, timeout=20,
        )
        return out.stdout.decode("utf-8", "ignore")
    except (subprocess.TimeoutExpired, Exception):
        return ""


def tag(pattern, doc, flags=re.I | re.S):
    m = re.search(pattern, doc, flags)
    return html.unescape(m.group(1)).strip() if m else ""


def extract(doc):
    """Pull the facts a profile needs out of raw HTML."""
    body = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", doc, flags=re.I | re.S)
    text = html.unescape(re.sub(r"<[^>]+>", " ", body))
    text = re.sub(r"\s+", " ", text).strip()

    headings = [
        html.unescape(re.sub(r"<[^>]+>", "", h)).strip()
        for h in re.findall(r"<h[12][^>]*>(.*?)</h[12]>", body, re.I | re.S)
    ]
    headings = [h for h in headings if h][:12]

    emails = sorted(set(re.findall(r"[\w.+-]+@[\w-]+\.[\w.-]+", text)))
    emails = [e for e in emails if not e.lower().endswith((".png", ".jpg", ".gif"))]

    # JS/bot challenge pages (Cloudflare etc.) return garbage, not content.
    blocked = bool(re.match(r"(checking your browser|just a moment|please wait)", text, re.I))

    return {
        "blocked": blocked,
        "title": tag(r"<title[^>]*>(.*?)</title>", doc),
        "meta_description": tag(r'<meta[^>]+name=["\']description["\'][^>]+content=["\'](.*?)["\']', doc),
        "meta_keywords": tag(r'<meta[^>]+name=["\']keywords["\'][^>]+content=["\'](.*?)["\']', doc),
        "og_description": tag(r'<meta[^>]+property=["\']og:description["\'][^>]+content=["\'](.*?)["\']', doc),
        "headings": headings,
        "emails": emails[:5],
        "text_excerpt": text[:1500],
        "text_len": len(text),
    }


def parse_address(addr):
    """Split the scraped address string into structured pieces."""
    pin = re.search(r"\b(\d{6})\b", addr)
    state = next((s for s in ("Delhi", "Haryana", "Uttar Pradesh") if s in addr), "")
    city = "New Delhi" if "New Delhi" in addr else ("Delhi" if "Delhi" in addr else "")
    return {"pincode": pin.group(1) if pin else "", "city": city, "state": state}


def run(sample=None):
    rows = [r for r in csv.DictReader(open("Data.csv")) if classify(r["WebSite"]) == "real"]
    if sample:
        rows = rows[:sample]
    out = []
    for r in rows:
        doc = fetch(r["WebSite"])
        rec = {
            "company_name": r["Name"],
            "phone": r["Phone"],
            "website": r["WebSite"],
            "scraped_category": r["Category"],
            **parse_address(r["Address"]),
            "fetched": bool(doc),
            "extracted": extract(doc) if doc else None,
        }
        out.append(rec)
        if not doc:
            status = "FETCH FAILED"
        elif rec["extracted"]["blocked"]:
            status = "JS-WALLED"
        else:
            status = f"{rec['extracted']['text_len']}c"
        print(f"  [{status:>12}] {r['Name'][:45]}")
    json.dump(out, open("profiles_extracted.json", "w"), indent=2, ensure_ascii=False)
    ok = sum(1 for r in out if r["fetched"])
    print(f"\n{ok}/{len(out)} fetched -> profiles_extracted.json")


def test():
    doc = """<html><head><title>Acme Seals - Rubber Products</title>
    <meta name="description" content="Leading rubber seal manufacturer in Delhi.">
    <meta name="keywords" content="oil seals, o-rings, gaskets"></head>
    <body><h1>Rubber Seals & O-Rings</h1><script>var x=1</script>
    <p>Contact us at sales@acme.in for bulk orders.</p></body></html>"""
    e = extract(doc)
    assert e["title"] == "Acme Seals - Rubber Products", e["title"]
    assert e["meta_description"].startswith("Leading rubber"), e
    assert "oil seals" in e["meta_keywords"], e
    assert e["headings"] == ["Rubber Seals & O-Rings"], e["headings"]
    assert e["emails"] == ["sales@acme.in"], e["emails"]
    assert "var x" not in e["text_excerpt"], "script not stripped"
    assert e["blocked"] is False, e
    assert extract("<html><body>Just a moment... enable JavaScript</body></html>")["blocked"]
    assert classify("https://www.facebook.com/x") == "skip"
    assert parse_address("Foo, New Delhi, Delhi, 110042")["pincode"] == "110042"
    print("ok")


if __name__ == "__main__":
    if sys.argv[1:2] == ["test"]:
        test()
    elif sys.argv[1:2] == ["--sample"]:
        run(sample=int(sys.argv[2]))
    else:
        run()
