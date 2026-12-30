"""
Website discovery: keyword + location -> websites of real businesses.

Only supported APIs are used; Google result pages are never scraped.

  google_places  Google Places API (New), Text Search. Official Google
                 business listings including each business's website.
  serper         Serper.dev, Google web search results through an API.

Results live in the search job only. Nothing is written to the database
until the user studies a website, which reads the business's own site.
"""

import logging
import re
import time
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlparse

import requests

from config.settings import settings
from database.db import find_lead_by_website, site_key
from scraper import website_analyzer

logger = logging.getLogger(__name__)
MAX_RESULTS = 100
MAX_PAGES = 15
TIMEOUT = (5, 20)

PLACES_URL = "https://places.googleapis.com/v1/places:searchText"
PLACES_FIELDS = ",".join(["nextPageToken"] + [f"places.{f}" for f in (
    "id", "displayName", "formattedAddress", "websiteUri", "internationalPhoneNumber", "primaryTypeDisplayName", "businessStatus")])
SERPER_URL = "https://google.serper.dev/search"

# Not the website of one business: social networks, directories, marketplaces,
# map/review sites, encyclopedias and media.
EXCLUDED_DOMAINS = {
    "facebook.com": "social network", "instagram.com": "social network", "linkedin.com": "social network",
    "twitter.com": "social network", "x.com": "social network", "tiktok.com": "social network", "youtube.com": "social network",
    "pinterest.com": "social network", "threads.net": "social network", "reddit.com": "social network", "quora.com": "social network",
    "wa.me": "messaging link", "whatsapp.com": "messaging link", "t.me": "messaging link", "linktr.ee": "link page",
    "google.com": "search or map page", "goo.gl": "search or map page", "bing.com": "search or map page", "apple.com": "search or map page",
    "mapquest.com": "search or map page", "waze.com": "search or map page",
    "wikipedia.org": "encyclopedia", "wikidata.org": "encyclopedia", "medium.com": "article site", "blogspot.com": "article site",
    "amazon.com": "marketplace", "ebay.com": "marketplace", "etsy.com": "marketplace", "daraz.pk": "marketplace", "alibaba.com": "marketplace",
    **{d: "directory" for d in (
        "yelp.com", "yellowpages.com", "yellowpages.com.pk", "businesslist.pk", "bbb.org", "manta.com", "tripadvisor.com", "foursquare.com",
        "angi.com", "homeadvisor.com", "thumbtack.com", "houzz.com", "justdial.com", "sulekha.com", "indiamart.com", "trustpilot.com",
        "clutch.co", "goodfirms.co", "designrush.com", "crunchbase.com", "zoominfo.com", "dnb.com", "glassdoor.com", "indeed.com",
        "healthgrades.com", "zocdoc.com", "webmd.com", "vitals.com", "whatclinic.com", "marham.pk", "oladoc.com", "practo.com",
        "opencare.com", "doctify.com", "treatwell.co.uk", "yell.com", "hotfrog.com", "cylex.com", "cybo.com", "brownbook.net", "chamberofcommerce.com",
        "nextdoor.com", "groupon.com", "opentable.com", "doordash.com", "ubereats.com", "foodpanda.pk", "booking.com", "expedia.com",
        "zillow.com", "realtor.com", "zameen.com", "olx.com.pk", "pakwheels.com", "threebestrated.com", "bark.com", "checkatrade.com")},
}
LIST_PAGE = re.compile(r"^\s*(the\s+)?(top|best)\s+\d+\b|\b\d+\s+(best|top)\b|\bbest\b.+\b(near me|in 20\d\d)\b|"
                       r"\blist of\b|\bdirectory\b|\bjobs? in\b|\bsalary\b", re.I)
SHARED_HOSTS = ("sites.google.com",)  # the path, not the host, identifies the business
STOP_WORDS = {"in", "the", "a", "an", "and", "of", "for", "near", "me", "best", "top", "companies", "company", "services", "service", "business", "businesses"}


class DiscoveryError(RuntimeError):
    """A problem the user can act on (missing key, quota, rejected request)."""


def providers():
    return [
        {"key": "google_places", "name": "Google Places", "configured": bool(settings.google_places_api_key),
         "detail": "Official Google business listings with their websites.", "setting": "GOOGLE_PLACES_API_KEY"},
        {"key": "serper", "name": "Google web search (Serper)", "configured": bool(settings.serper_api_key),
         "detail": "Google web results through the Serper.dev API.", "setting": "SERPER_API_KEY"},
    ]


def _post(name, url, headers, body):
    for attempt in (1, 2, 3):
        try:
            r = requests.post(url, headers=headers, json=body, timeout=TIMEOUT)
        except requests.RequestException as exc:
            if attempt == 3:
                raise DiscoveryError(f"{name} could not be reached ({type(exc).__name__}).") from exc
            time.sleep(attempt)
            continue
        if r.status_code in (500, 502, 503, 504) and attempt < 3:
            time.sleep(attempt)
            continue
        break
    if r.status_code == 200:
        try:
            return r.json()
        except ValueError as exc:
            raise DiscoveryError(f"{name} returned an unreadable answer.") from exc
    try:
        data = r.json()
        reason = (data.get("error") or {}).get("message") if isinstance(data.get("error"), dict) else data.get("message")
    except (ValueError, AttributeError):
        reason = ""
    for secret in (settings.google_places_api_key, settings.serper_api_key):
        if secret:
            reason = str(reason or "").replace(secret, "***")
    hint = {400: "The request or API key was rejected", 401: "The API key was rejected",
            403: "The API key is not allowed to use this API, or the account has no credit",
            429: "The search quota is used up for now"}.get(r.status_code, f"The request failed (HTTP {r.status_code})")
    raise DiscoveryError(f"{name}: {hint}." + (f" {str(reason)[:200]}" if reason else ""))


def _google_places(keyword, location, country):
    """Yield one page of candidates at a time, following Google's page tokens."""
    body = {"textQuery": f"{keyword} in {location}" if location else keyword, "pageSize": 20}
    if country:
        body["regionCode"] = country.upper()
    headers = {"X-Goog-Api-Key": settings.google_places_api_key, "X-Goog-FieldMask": PLACES_FIELDS}
    token = ""
    for _ in range(MAX_PAGES):
        data = _post("Google Places", PLACES_URL, headers, {**body, **({"pageToken": token} if token else {})})
        yield [{
            "url": p.get("websiteUri") or "", "name": (p.get("displayName") or {}).get("text", ""),
            "description": (p.get("primaryTypeDisplayName") or {}).get("text", ""),
            "address": p.get("formattedAddress") or "", "phone": p.get("internationalPhoneNumber") or "",
            "closed": p.get("businessStatus") == "CLOSED_PERMANENTLY", "provider": "google_places",
        } for p in data.get("places") or [] if isinstance(p, dict)]
        token = data.get("nextPageToken") or ""
        if not token:
            return


def _serper(keyword, location, country):
    query = f"{keyword} {location}".strip()
    for page in range(1, MAX_PAGES + 1):
        body = {"q": query, "page": page, "num": 10}
        if country:
            body["gl"] = country.lower()
        rows = _post("Serper", SERPER_URL, {"X-API-KEY": settings.serper_api_key}, body).get("organic") or []
        if not rows:
            return
        yield [{"url": r.get("link") or "", "name": r.get("title") or "", "description": r.get("snippet") or "",
                "address": "", "phone": "", "closed": False, "provider": "serper"} for r in rows if isinstance(r, dict)]


SOURCES = {"google_places": _google_places, "serper": _serper}


def _excluded(url):
    host = (urlparse(url).hostname or "").lower().removeprefix("www.")
    if host in SHARED_HOSTS:
        return ""
    if host.endswith((".gov", ".edu")) or re.search(r"\.(gov|edu)\.[a-z]{2}$", host):
        return "government or education site"
    for domain, reason in EXCLUDED_DOMAINS.items():
        # yelp.co.uk, tripadvisor.in ... belong to the same directory
        brand = domain.split(".")[0]
        if host == domain or host.endswith("." + domain) or (
                reason == "directory" and len(brand) >= 4 and re.fullmatch(rf"(.+\.)?{re.escape(brand)}\.(com?\.)?[a-z]{{2,3}}", host)):
            return reason
    return ""


def business_key(url):
    p = urlparse(url)
    host = site_key(url)
    return host + p.path.rstrip("/").lower() if host in SHARED_HOSTS else host


def home_page(url):
    """The website's own start page, without tracking parameters or deep paths."""
    p = urlparse(url)
    if (p.hostname or "").lower() in SHARED_HOSTS:
        return f"https://{p.netloc}{p.path}"
    return f"{p.scheme}://{p.netloc.lower()}/"


def _words(text):
    return {w[:-1] if len(w) > 3 and w.endswith("s") and not w.endswith("ss") else w
            for w in re.findall(r"[^\W_]{2,}", str(text or "").lower())}


def relevance(candidate, keyword, location):
    """0-100: how clearly the listing itself matches the keyword and the place."""
    wanted = _words(keyword) - STOP_WORDS or _words(keyword)
    text = _words(f"{candidate['name']} {candidate['description']}")
    host = site_key(candidate["url"])
    hits = {w for w in wanted if w in text or (len(w) > 3 and (w in host or any(t.startswith(w[:5]) for t in text)))}
    score = 60 * len(hits) / max(1, len(wanted))
    if candidate["provider"] == "google_places":
        score = 20 + score * 2 / 3  # Google matched the business to the query itself
    places = _words(location) - STOP_WORDS
    if places:
        around = _words(f"{candidate['address']} {candidate['name']} {candidate['description']}") | _words(host)
        score += 40 * len(places & around) / len(places)
    return round(score)


def search(keyword, location="", limit=20, provider="auto", country="", progress=None):
    """Find up to `limit` reachable business websites. See the module docstring."""
    keyword, location = " ".join(str(keyword or "").split()), " ".join(str(location or "").split())
    if len(keyword) < 2:
        raise DiscoveryError("Enter a keyword, for example Dental Clinics.")
    limit = max(1, min(MAX_RESULTS, int(limit)))
    ready = [p["key"] for p in providers() if p["configured"]]
    chosen = ready if provider in ("", "auto") else [provider]
    if provider not in ("", "auto", *SOURCES):
        raise DiscoveryError("Unknown search provider.")
    if not chosen or any(key not in ready for key in chosen):
        needed = " or ".join(p["setting"] for p in providers() if provider in ("", "auto", p["key"]))
        raise DiscoveryError(f"Website discovery is not configured. Add {needed} to the backend .env file and restart the backend.")

    results, excluded, unreachable, warnings, seen = [], [], [], [], set()
    pages = found = 0

    def report(message):
        if progress:
            progress(min(len(results), limit), limit, message)

    def skip(candidate, reason):
        excluded.append({"url": candidate["url"], "name": candidate["name"], "reason": reason})

    with ThreadPoolExecutor(max_workers=6, thread_name_prefix="site-check") as pool:
        for key in chosen:
            source = SOURCES[key](keyword, location, country)
            while len(results) < limit:
                report(f"Searching {key.replace('_', ' ')}, page {pages + 1}...")
                try:
                    rows = next(source, None)
                except DiscoveryError as exc:
                    # Keep what was already found; a failing provider is reported, not hidden.
                    warnings.append(str(exc))
                    break
                if rows is None:
                    break
                pages += 1
                found += len(rows)
                batch = []
                for row in rows:
                    if row["closed"]:
                        skip(row, "permanently closed")
                    elif not row["url"]:
                        skip(row, "no website listed")
                    else:
                        try:
                            row["url"] = website_analyzer.normalize_url(row["url"])
                        except website_analyzer.UrlError:
                            skip(row, "invalid website address")
                            continue
                        reason = _excluded(row["url"])
                        if not reason and key == "serper" and LIST_PAGE.search(row["name"]):
                            reason = "list or article page"
                        if reason:
                            skip(row, reason)
                            continue
                        row["score"] = relevance(row, keyword, location)
                        if key == "serper" and row["score"] < 20:
                            skip(row, "does not match the keyword")
                            continue
                        identity = business_key(row["url"])
                        if identity in seen:
                            skip(row, "duplicate website")
                            continue
                        seen.add(identity)
                        row["url"] = home_page(row["url"])
                        batch.append(row)
                report(f"Opening {len(batch)} website(s) to check them...")
                for row, check in zip(batch, pool.map(lambda r: website_analyzer.check_site(r["url"]), batch)):
                    if not check["reachable"]:
                        unreachable.append({"url": row["url"], "name": row["name"], "reason": check["error"]})
                        continue
                    final = check["final_url"]
                    identity = business_key(final)
                    if identity != business_key(row["url"]):
                        reason = _excluded(final) or ("duplicate website" if identity in seen else "")
                        if reason:
                            skip(row, f"redirects to another site ({reason})")
                            continue
                        seen.add(identity)
                        row["url"] = home_page(final)
                    lead = find_lead_by_website(row["url"])
                    results.append({
                        "url": row["url"], "name": row["name"] or check["title"], "description": row["description"],
                        "address": row["address"], "phone": row["phone"], "provider": row["provider"], "score": row["score"],
                        "page_title": check["title"], "lead_id": lead["id"] if lead else None,
                        "already_emailed": bool(lead and int(lead.get("email_sent") or 0)),
                    })
                    report(f"{len(results)} website(s) found")
    if not results and warnings:
        raise DiscoveryError(" ".join(warnings))
    results.sort(key=lambda r: -r["score"])  # stable: provider order decides ties
    results = results[:limit]
    logger.info("Discovery %r in %r: %s listed, %s usable, %s excluded, %s unreachable, %s page(s)",
                keyword, location, found, len(results), len(excluded), len(unreachable), pages)
    return {"keyword": keyword, "location": location, "requested": limit, "results": results, "excluded": excluded,
            "unreachable": unreachable, "warnings": warnings, "listed": found, "pages": pages}
