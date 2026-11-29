"""Fresh read of a lead's own site before Write with Claude writes them a message.

The writer used to judge people only from the notes saved when they were found,
sometimes weeks old, so messages named the wrong product or went to people who
were not a fit. This reads the homepage (and /pricing) now and hands the writer
what the site itself says: title, description, headings, a text excerpt, prices
seen, whether the person's name or the product name appears, and plain flags.

Public pages only, nothing is sent. Never reads LinkedIn.

  python3 site_check.py https://example.com "Jane Doe" "Example"
"""
import concurrent.futures as cf
import html
import json
import re
import sys
from datetime import datetime

from lead_finder import fetch

PRICE_RE = re.compile(r"(?:\$|USD\s?|€|£)\s?(\d{1,4}(?:[.,]\d{1,2})?)\s*(?:/|per\s)?\s*(mo|month|yr|year|user|seat)?", re.I)
# Words that say the company sells a service, not software it runs itself.
AGENCY_RE = re.compile(r"\b(our agency|we are an? [\w -]{0,30}agency|we'?re an? [\w -]{0,30}agency|consultancy|"
                       r"consulting firm|we build (?:apps|websites|software|products) for (?:you|clients|startups)|"
                       r"development services|hire (?:our|a) (?:team|developers)|our services|our clients include|"
                       r"book a (?:free )?(?:consultation|discovery call)|bpo|outsourc\w*|done[- ]for[- ]you|"
                       r"dedicated (?:sdrs?|developers|team|va|assistants?)|staffing|recruitment agency)\b", re.I)
# SEO / GEO / AI-visibility tools sell what SupaCite sells.
RIVAL_RE = re.compile(r"\b(seo (?:tool|platform|software|agency|audit)|rank tracker|keyword research tool|"
                      r"backlink|generative engine optimi[sz]ation|\bgeo\b tool|ai visibility|ai search visibility|"
                      r"llm visibility|answer engine optimi[sz]ation|ai seo|programmatic seo|seo content|"
                      r"blog (?:writer|automation|autopilot)|ai blog)", re.I)
# Signs the company may be bigger than SupaCite's buyer (over about $20K a month).
BIG_RE = re.compile(r"(\benterprise\b|fortune 500|trusted by (?:over )?[\d,.]+k?\+? (?:companies|teams|businesses|brands|customers)|"
                    r"series [abc]\b|backed by)", re.I)
PARKED_RE = re.compile(r"(domain (?:is )?for sale|buy this domain|parked free|this domain may be for sale|"
                       r"under construction|hugedomains|sedo\.com|join the waitlist|launching soon)", re.I)


def _text(h):
    h = re.sub(r"(?is)<(script|style|noscript|svg)[^>]*>.*?</\1>", " ", h)
    h = re.sub(r"(?s)<[^>]+>", " ", h)
    return re.sub(r"\s+", " ", html.unescape(h)).strip()


def _meta(h, name):
    m = re.search(r'<meta[^>]+(?:name|property)=["\']%s["\'][^>]*content=["\']([^"\']*)' % re.escape(name), h, re.I) \
        or re.search(r'<meta[^>]+content=["\']([^"\']*)["\'][^>]*(?:name|property)=["\']%s["\']' % re.escape(name), h, re.I)
    return html.unescape(m.group(1)).strip() if m else ""


def _tags(h, tag, n):
    out = []
    for m in re.finditer(r"(?is)<%s[^>]*>(.*?)</%s>" % (tag, tag), h):
        t = _text(m.group(1))
        if t and t not in out:
            out.append(t[:160])
        if len(out) >= n:
            break
    return out


def _norm(s):
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


def _get(url):
    try:
        status, final, body = fetch(url, timeout=10, max_bytes=1_500_000)
        return status, final, body
    except Exception as e:
        code = getattr(e, "code", None)       # HTTPError: the server answered, with a refusal
        return code, url, str(e)[:120]


def check(site, name="", product=""):
    """What the site says right now. Never raises."""
    out = {"checked": datetime.now().strftime("%Y-%m-%d %H:%M"), "site": site or "", "loads": False, "flags": []}
    if not site:
        out["flags"].append("no site on file: product facts cannot be checked")
        return out
    url = site if site.startswith("http") else "https://" + site
    url = url.rstrip("/")
    with cf.ThreadPoolExecutor(2) as ex:
        home_f, price_f = ex.submit(_get, url), ex.submit(_get, url + "/pricing")
        status, final, body = home_f.result()
        pstatus, _, pbody = price_f.result()
    if status in (401, 403, 429, 503):
        out["error"] = "HTTP %s" % status
        out["blocked"] = True
        out["flags"].append("the site blocks automatic readers (HTTP %s): it is up, but nothing was read, "
                            "so use only the saved notes and flag the message for a check" % status)
        return out
    if not status or status >= 400 or len(body) < 200:
        out["error"] = body if not status else "HTTP %s" % status
        out["flags"].append("site does not load: do not state anything about the product")
        return out
    out["loads"] = True
    out["final_url"] = final
    if re.sub(r"^https?://(www\.)?", "", final).split("/")[0] != re.sub(r"^https?://(www\.)?", "", url).split("/")[0]:
        out["flags"].append("site redirects to another domain: " + final)
    text = _text(body)
    ptext = _text(pbody) if pstatus and pstatus < 400 else ""
    t = re.search(r"(?is)<title[^>]*>(.*?)</title>", body)
    out["title"] = _text(t.group(1))[:160] if t else ""
    out["description"] = (_meta(body, "description") or _meta(body, "og:description"))[:300]
    out["h1"] = _tags(body, "h1", 2)
    out["h2"] = _tags(body, "h2", 6)
    out["excerpt"] = text[:1200]
    if len(text) < 300:
        out["flags"].append("the page is almost all script (little readable text): facts are thin, flag the message")
    prices = []
    for src in (text, ptext):
        for m in PRICE_RE.finditer(src):
            try:
                v = float(m.group(1).replace(",", "."))
            except ValueError:
                continue
            if 5 <= v <= 5000:
                prices.append(v)
    out["prices_seen"] = sorted(set(prices))[:8]
    out["pricing_page"] = bool(ptext) and len(ptext) > 300
    whole = (text + " " + ptext).lower()
    if product:
        out["product_named_on_site"] = _norm(product)[:20] in _norm(whole) if _norm(product) else False
        if not out["product_named_on_site"]:
            out["flags"].append("the site never names the product '%s': check this is the right site" % product)
    if name:
        last = (name.split() or [""])[-1]
        out["person_named_on_site"] = len(last) > 2 and last.lower() in whole
    # Judged on the title and headings: "coming soon" in a roadmap menu is not a parked site.
    if PARKED_RE.search(" ".join([out["title"], out["description"]] + out["h1"])) or len(text) < 400 and PARKED_RE.search(text):
        out["flags"].append("looks parked, for sale or not launched")
    # Judge what the company says it is (title, description, headings), not the
    # whole page: customer quotes on the page mention agencies and SEO all the time.
    selfdesc = " ".join([out["title"], out["description"]] + out["h1"] + out["h2"])
    m = AGENCY_RE.search(selfdesc) or re.search(r"\bagency\b", out["title"] + " " + " ".join(out["h1"]), re.I)
    if m:
        out["flags"].append("describes itself like an agency or service, not a product: '%s'" % m.group(0))
    m = RIVAL_RE.search(selfdesc)
    if m:
        out["flags"].append("may be an SEO / AI-visibility tool (a rival): '%s'" % m.group(0))
    m = BIG_RE.search(selfdesc) or BIG_RE.search(text[:3000])
    if m:
        out["flags"].append("may be too big for SupaCite (over about $20K a month): '%s'" % m.group(0))
    if not prices and not out["pricing_page"]:
        out["flags"].append("no price seen on the homepage or /pricing")
    return out


if __name__ == "__main__":
    print(json.dumps(check(*sys.argv[1:4]), indent=1, ensure_ascii=False))
