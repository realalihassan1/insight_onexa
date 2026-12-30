"""
Read a company's public website for Website-Based Smart Outreach.

fetch_site(url) returns the readable text of the home page and the most
useful pages of the same website (contact, about, services, products,
solutions...), plus the email addresses, phone numbers and visible features
printed on them. It never guesses: when the site can't be reached the
result says so (reachable=False) and why.

How a site is read:
* plain HTTP first; Chromium (scraper/browser_renderer) only for pages whose
  HTML is empty without JavaScript;
* at most SCRAPER_MAX_PAGES pages, same website only, each page once;
* robots.txt rules that can be read are followed, and requests are spaced;
* every address, including each redirect, is checked: only public http(s)
  hosts are fetched, never this computer or a private network.
"""

import hashlib
import ipaddress
import json
import logging
import re
import socket
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from urllib.parse import unquote, urljoin, urlparse
from urllib.robotparser import RobotFileParser

import requests
from bs4 import BeautifulSoup

from config.settings import settings
from scraper.contact_extractor import extract

logger = logging.getLogger(__name__)

# Tests point the analyzer at local web servers.
ALLOW_PRIVATE_HOSTS = False

MAX_PAGES = settings.scraper_max_pages
PAGE_TEXT_LIMIT = 6000
MAX_BYTES = 3_000_000
MAX_REDIRECTS = 6
MAX_CRAWL_DELAY = 5
SITE_TIME_LIMIT = 120
THIN_TEXT = 200
TIMEOUT = (5, 12)
MAX_CONCURRENT_SITES = 6
TEMPORARY_STATUS = {429, 502, 503, 504}

# Most useful first. A page's place in this list decides when it is read.
PAGE_KINDS = (
    ("contact", ("contact", "get-in-touch", "kontakt", "contacto")),
    ("about", ("about", "who-we-are", "our-story", "company")),
    ("services", ("service", "what-we-do", "treatment", "capabilit", "practice-area")),
    ("solutions", ("solution", "product", "platform", "industr")),
    ("booking", ("book", "appointment", "quote", "estimate", "order", "reserv")),
    ("team", ("team", "staff", "doctors", "people")),
    ("work", ("project", "portfolio", "our-work", "case-stud", "work", "gallery", "client")),
    ("details", ("pricing", "faq", "how-it-works", "process", "location", "support")),
)
SKIP_PATH = re.compile(
    r"\.(pdf|jpe?g|png|gif|webp|svg|zip|docx?|xlsx?|pptx?|mp4|mp3|xml|json|css|js)$|"
    r"/(wp-(admin|json|login|content)|login|log-in|signin|sign-in|register|cart|checkout|my-account|"
    r"privacy|terms|cookie|legal|feed|tag|author|category|page/\d+)(/|$|[-.])", re.I)
FALLBACK_PATHS = ("contact", "about", "services", "projects")
_EMAIL = re.compile(r"^[^@\s<>(),;:\"\[\]]+@[^@\s<>(),;:\"\[\]]+\.[a-z]{2,}$", re.I)
JUNK_EMAIL = re.compile(r"\.(png|jpe?g|gif|svg|webp)$|@(example|domain|email|yourdomain|sentry|wixpress)\.|"
                        r"^(no-?reply|do-?not-?reply|mailer-daemon|postmaster)@", re.I)

# Things a visitor can see on a page. Only what is present is reported;
# nothing is concluded from something being absent.
FEATURE_MARKERS = (
    ("Online booking or scheduling tool", ("calendly.com", "acuityscheduling", "simplybook", "setmore", "zocdoc", "squareup.com/appointments", "booksy")),
    ("Live chat or messaging widget", ("intercom", "tawk.to", "drift.com", "crisp.chat", "livechatinc", "zdassets", "tidio", "hs-scripts")),
    ("WhatsApp contact link", ("wa.me/", "api.whatsapp.com")),
    ("Online shop", ("cdn.shopify", "woocommerce", "bigcommerce", "add-to-cart")),
    ("Embedded online form", ("typeform.com", "jotform", "docs.google.com/forms", "hsforms")),
    ("Newsletter sign-up", ("list-manage.com", "klaviyo")),
)


def clean_emails(found):
    """Real-looking addresses only (no empty mailto:, image names or placeholders)."""
    cleaned = []
    for raw in found:
        email = re.sub(r"^(?:mailto:)+", "", str(raw or "").strip(), flags=re.I)
        email = email.split("?", 1)[0].strip(" \t\r\n<>\"'.,;()[]{}")
        email = email.lower()
        if _EMAIL.fullmatch(email) and not JUNK_EMAIL.search(email):
            cleaned.append(email)
    return list(dict.fromkeys(cleaned))


class UrlError(ValueError):
    """The address the user typed can't be used."""


def normalize_url(raw):
    url = str(raw or "").strip()
    if not url:
        raise UrlError("Enter a website address, for example www.company.com.")
    if not re.match(r"^https?://", url, re.I):
        if "://" in url:
            raise UrlError("Only http:// and https:// website addresses are supported.")
        url = "https://" + url
    p = urlparse(url)
    host = (p.hostname or "").lower()
    if not host or (" " in host) or ("." not in host and host != "localhost"):
        raise UrlError(f'"{raw}" doesn\'t look like a website address.')
    return url


def _check_public(url):
    if ALLOW_PRIVATE_HOSTS:
        return
    host = urlparse(url).hostname or ""
    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror:
        return  # reported as "could not find this website" by the request
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if not ip.is_global or ip.is_multicast:
            raise UrlError("This address points to a private network or this computer, so it can't be analysed.")


def _friendly_error(exc):
    text = str(exc)
    if isinstance(exc, requests.exceptions.Timeout):
        return "The website did not respond in time."
    if isinstance(exc, requests.exceptions.SSLError):
        return "The website's security certificate could not be verified."
    if isinstance(exc, requests.exceptions.ConnectionError):
        if "NameResolution" in text or "getaddrinfo" in text or "Name or service not known" in text:
            return "This website address could not be found (check the spelling)."
        return "Could not connect to the website."
    if isinstance(exc, (UrlError, FetchError)):
        return text
    return f"The website could not be read ({type(exc).__name__})."


class FetchError(RuntimeError):
    """The server answered, but not with a page we may read."""

    def __init__(self, message, status=0):
        super().__init__(message)
        self.status = status


def rank_emails(emails, site_url=""):
    """Best contact address first: the company's own domain and general inboxes win."""
    host = (urlparse(str(site_url or "")).hostname or "").removeprefix("www.")

    def score(email):
        local, _, domain = email.partition("@")
        own = bool(host) and (domain == host or host.endswith("." + domain) or domain.endswith("." + host))
        free = domain in FREE_MAILBOXES
        if re.match(r"^(info|contact|hello|office|enquir|inquir|sales|admin|mail|reception|studio|team|support)", local):
            role = 0
        elif re.match(r"^(career|jobs?|hr|recruit|privacy|legal|dpo|gdpr|abuse|webmaster|billing|press|media)", local):
            role = 2
        else:
            role = 1
        return (0 if own else 1 if free else 2, role)

    return [e for _, e in sorted(enumerate(emails), key=lambda pair: (score(pair[1]), pair[0]))]


FREE_MAILBOXES = {"gmail.com", "yahoo.com", "hotmail.com", "outlook.com", "live.com", "icloud.com", "aol.com", "ymail.com", "proton.me", "protonmail.com"}


def _structured_data(soup):
    """Organisation details from JSON-LD: (facts for the reader, emails, phones)."""
    facts, emails, phones = [], [], []

    def walk(node, depth=0):
        if depth > 5:
            return
        if isinstance(node, list):
            for item in node[:30]:
                walk(item, depth + 1)
        elif isinstance(node, dict):
            kinds = node.get("@type")
            kinds = " ".join(map(str, kinds)) if isinstance(kinds, list) else str(kinds or "")
            if kinds and not re.search(r"WebPage|WebSite|Breadcrumb|ImageObject|SearchAction|ListItem|Article|Person|Review|Rating", kinds):
                address = node.get("address")
                if isinstance(address, dict):
                    address = ", ".join(str(address[k]) for k in ("streetAddress", "addressLocality", "addressRegion", "addressCountry")
                                        if isinstance(address.get(k), str))
                for label, value in (("Type", kinds), ("Name", node.get("name")), ("Description", node.get("description")),
                                     ("Address", address), ("Area served", node.get("areaServed"))):
                    if isinstance(value, str) and value.strip():
                        facts.append(f"{label}: {' '.join(value.split())[:300]}")
            for key, target in (("email", emails), ("telephone", phones)):
                if isinstance(node.get(key), str):
                    target.append(node[key].strip())
            for value in node.values():
                if isinstance(value, (dict, list)):
                    walk(value, depth + 1)

    for tag in soup.find_all("script", attrs={"type": re.compile("ld\\+json", re.I)})[:10]:
        try:
            walk(json.loads(tag.string or ""))
        except ValueError:
            continue
    return list(dict.fromkeys(facts))[:12], emails, phones


def _features(soup, html):
    found = []
    lowered = html.lower()
    for label, markers in FEATURE_MARKERS:
        marker = next((m for m in markers if m in lowered), None)
        if marker:
            found.append(f"{label} ({marker.strip('/')})")
    for form in soup.find_all("form")[:6]:
        fields = [str(f.get("placeholder") or f.get("aria-label") or f.get("name") or "").strip()
                  for f in form.find_all(["input", "textarea", "select"])
                  if str(f.get("type") or "").lower() not in ("hidden", "submit", "button", "search")]
        fields = [f[:40] for f in dict.fromkeys(fields) if f]
        if len(fields) >= 2:
            found.append("Form with fields: " + ", ".join(fields[:8]))
    return list(dict.fromkeys(found))[:12]


def _page(url, html):
    soup = BeautifulSoup(html, "html.parser")
    contacts = extract(html)
    title = soup.title.get_text(" ", strip=True) if soup.title else ""
    meta = (soup.find("meta", attrs={"name": re.compile("^description$", re.I)})
            or soup.find("meta", attrs={"property": "og:description"}))
    og_name = soup.find("meta", attrs={"property": "og:site_name"})
    headings = [h.get_text(" ", strip=True) for h in soup.find_all(["h1", "h2", "h3"])][:25]
    links = [(a.get("href", ""), a.get_text(" ", strip=True)[:80]) for a in soup.find_all("a", href=True)]
    facts, ld_emails, ld_phones = _structured_data(soup)
    features = _features(soup, html)
    tel = [unquote(href[4:]).strip() for href, _ in links if href.lower().startswith("tel:")]
    for tag in soup(["script", "style", "noscript", "svg", "iframe", "template"]):
        tag.decompose()
    text = re.sub(r"\s+", " ", soup.get_text(" ", strip=True)).strip()
    if len(text) > PAGE_TEXT_LIMIT:
        # Long page: drop menus and footers first so the limit is spent on content.
        for tag in soup(["nav", "footer", "aside", "form"]):
            tag.decompose()
        content = re.sub(r"\s+", " ", soup.get_text(" ", strip=True)).strip()
        text = content if len(content) >= 1000 else text
    return {
        "url": url,
        "title": title[:200],
        "description": (meta.get("content") or "" if meta else "")[:400],
        "site_name": (og_name.get("content") or "" if og_name else "")[:120],
        "headings": [h for h in dict.fromkeys(headings) if h][:25],
        "text": text[:PAGE_TEXT_LIMIT],
        "structured": facts,
        "features": features,
        "_links": links,
        "_emails": contacts["emails"] + ld_emails,
        "_phones": tel + ld_phones + contacts["phones"],
    }


def _host(url):
    p = urlparse(url)
    return (p.hostname or "").lower().removeprefix("www.") + (f":{p.port}" if p.port else "")


def _page_key(url):
    p = urlparse(url)
    return f"{_host(url)}{p.path.rstrip('/').lower()}"


def _page_rank(path, label=""):
    """Reading order of a page, or None when it is not one of the useful kinds."""
    target = f"{path} {label}".lower().replace(" ", "-")
    return next((i for i, (_, words) in enumerate(PAGE_KINDS) if any(w in target for w in words)), None)


def _related_links(base, links):
    """Useful pages of the same website, best first."""
    ranked = {}
    for item in links:
        href, label = item if isinstance(item, tuple) else (item, "")
        try:
            u = urljoin(base, str(href).split("#", 1)[0].strip())
            p = urlparse(u)
            if p.scheme not in ("http", "https") or _host(u) != _host(base):
                continue
        except ValueError:  # malformed address on the page
            continue
        if not p.path.strip("/") or SKIP_PATH.search(p.path):
            continue
        rank = _page_rank(p.path, label)
        if rank is None:
            continue
        depth = p.path.strip("/").count("/")
        key = _page_key(u)
        value = (rank, depth, len(ranked), f"{p.scheme}://{p.netloc}{p.path}")
        if key not in ranked or value[:2] < ranked[key][:2]:
            ranked[key] = value
    ordered = sorted(ranked.values())
    # One page of every kind before the second page of any kind.
    rounds, counts = [], {}
    for value in ordered:
        counts[value[0]] = counts.get(value[0], 0) + 1
        rounds.append((counts[value[0]], *value))
    return [value[-1] for value in sorted(rounds)]


class _Reader:
    """Fetches the pages of one website: safe redirects, robots.txt, spacing, one retry."""

    def __init__(self, session=None):
        self.session = session or requests.Session()
        self.session.headers.setdefault("User-Agent", settings.user_agent)
        if self.session.headers["User-Agent"].startswith("python-requests"):
            self.session.headers["User-Agent"] = settings.user_agent
        self.agent = str(self.session.headers["User-Agent"])
        self.robots = {}
        self.last_request = 0.0

    def _request(self, url):
        """One GET with every redirect target checked before it is contacted."""
        for _ in range(MAX_REDIRECTS):
            _check_public(url)
            with self.session.get(url, timeout=TIMEOUT, allow_redirects=False, stream=True) as r:
                if r.is_redirect or r.is_permanent_redirect:
                    url = urljoin(url, r.headers.get("location", ""))
                    if urlparse(url).scheme not in ("http", "https"):
                        raise FetchError("The website redirects to an unsupported address.")
                    continue
                body = b""
                for chunk in r.iter_content(65536):
                    body += chunk
                    if len(body) >= MAX_BYTES:
                        break
                kind = r.headers.get("content-type", "").lower()
                encoding = r.encoding if "charset" in kind else None
                if not encoding:
                    match = re.search(rb"charset=[\"']?([\w-]+)", body[:2048], re.I)
                    encoding = match.group(1).decode("ascii", "ignore") if match else "utf-8"
                try:
                    text = body.decode(encoding, "replace")
                except LookupError:
                    text = body.decode("utf-8", "replace")
                return url, r.status_code, kind, text
        raise FetchError("The website redirects too many times.")

    def _rules(self, url):
        p = urlparse(url)
        root = f"{p.scheme}://{p.netloc}"
        if root not in self.robots:
            rules = None
            try:
                _, status, _, text = self._request(root + "/robots.txt")
                if status == 200 and not text.lstrip()[:1] == "<":
                    rules = RobotFileParser()
                    rules.parse(text.lstrip("\ufeff").splitlines())
            except (requests.RequestException, FetchError, UrlError):
                rules = None  # no readable rules
            self.robots[root] = rules
        return self.robots[root]

    def allowed(self, url):
        rules = self._rules(url)
        return rules is None or rules.can_fetch(self.agent, url)

    def _pause(self, url):
        rules = self.robots.get("{0.scheme}://{0.netloc}".format(urlparse(url)))
        delay = settings.scraper_page_delay_seconds
        if rules is not None:
            delay = max(delay, min(MAX_CRAWL_DELAY, float(rules.crawl_delay(self.agent) or 0)))
        wait = self.last_request + delay - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        self.last_request = time.monotonic()

    def get(self, url, *, retry=False):
        """(final_url, html) of a readable page; raises FetchError / RequestException."""
        if not self.allowed(url):
            raise FetchError("The website's robots.txt does not allow automated visits.")
        for attempt in (1, 2):
            self._pause(url)
            try:
                final, status, kind, text = self._request(url)
            except (requests.exceptions.Timeout, requests.exceptions.ConnectionError) as exc:
                missing = "NameResolution" in str(exc) or "getaddrinfo" in str(exc)
                if attempt == 1 and retry and not missing and not isinstance(exc, requests.exceptions.SSLError):
                    continue
                raise
            if status in TEMPORARY_STATUS and attempt == 1 and retry:
                time.sleep(1)
                continue
            break
        if status in (401, 403):
            raise FetchError(f"The website refused automated access (HTTP {status}).", status)
        if status == 429:
            raise FetchError("The website is limiting visits right now (HTTP 429). Try again later.", status)
        if status >= 400:
            raise FetchError(f"The website answered with an error (HTTP {status}).", status)
        if "html" not in kind:
            raise FetchError("not a web page")
        if _host(final) != _host(url) and not self.allowed(final):
            raise FetchError("The website's robots.txt does not allow automated visits.")
        return final, text


def _needs_browser(page, html):
    return len(page["text"]) < THIN_TEXT and bool(re.search(r"<script\b", html, re.I)) and (
        len(html) > 1500 or re.search(r"<script[^>]+src=|enable javascript|id=[\"'](root|app|__next)[\"']", html, re.I))


def _read_page(reader, url, *, retry=False):
    final, html = reader.get(url, retry=retry)
    page = _page(final, html)
    if settings.scraper_render_js and _needs_browser(page, html):
        from scraper import browser_renderer
        try:
            rendered_url, rendered = browser_renderer.render(final, user_agent=reader.agent, check_url=_check_public)
            richer = _page(rendered_url, rendered)
            if _host(rendered_url) == _host(final) and len(richer["text"]) > len(page["text"]):
                page = {**richer, "rendered": True}
        except browser_renderer.RenderError as exc:
            page["render_error"] = str(exc)
    return page


def _sitemap_links(reader, root):
    """Page addresses listed in /sitemap.xml (one nested level), as (url, "") pairs."""
    found, queue = [], [urljoin(root, "/sitemap.xml")]
    for index in range(3):
        if index >= len(queue):
            break
        try:
            _, status, _, text = reader._request(queue[index])
        except (requests.RequestException, FetchError, UrlError):
            continue
        if status != 200:
            continue
        for loc in re.findall(r"<loc>\s*([^<\s]+)\s*</loc>", text)[:500]:
            if loc.lower().endswith(".xml"):
                if "post" not in loc and _host(loc) == _host(root):
                    queue.append(loc)
            else:
                found.append((loc, ""))
    return found


def _empty_result(url, error=""):
    return {"url": url, "final_url": url, "reachable": False, "error": error, "pages": [], "failed_pages": [],
            "emails": [], "phones": [], "site_name": "", "text_chars": 0, "unread_pages": []}


def fetch_site(raw_url, session=None, max_pages=None):
    url = normalize_url(raw_url)
    _check_public(url)
    limit = max(1, int(max_pages or MAX_PAGES))
    result = _empty_result(url)
    reader = _Reader(session)
    started = time.monotonic()

    try:
        try:
            first = _read_page(reader, url, retry=True)
        except requests.exceptions.ConnectionError:
            # "company.com" was typed without a scheme: some sites only answer on http.
            if re.match(r"^https?://", str(raw_url).strip(), re.I):
                raise
            first = _read_page(reader, "http://" + url.split("://", 1)[1], retry=True)
    except UrlError as e:
        result["error"] = str(e)
        return result
    except (requests.RequestException, FetchError) as e:
        result["error"] = "The address does not open a web page." if str(e) == "not a web page" else _friendly_error(e)
        return result

    result["reachable"] = True
    result["final_url"] = first["url"] or url
    pages = [first]
    seen = {_page_key(result["final_url"]), _page_key(url)}
    fingerprints = {hashlib.sha1(first["text"].encode()).hexdigest()}
    candidates = _related_links(result["final_url"], first["_links"])
    guessed = set()
    if len(candidates) < 3:
        extra = _related_links(result["final_url"], _sitemap_links(reader, result["final_url"]))
        candidates = list(dict.fromkeys(candidates + extra))
    if len(candidates) < 3:
        root = "{0.scheme}://{0.netloc}/".format(urlparse(result["final_url"]))
        for path in FALLBACK_PATHS:
            guess = urljoin(root, path)
            if guess not in candidates:
                candidates.append(guess)
                guessed.add(guess)

    while candidates and len(pages) < limit and time.monotonic() - started < SITE_TIME_LIMIT:
        link = candidates.pop(0)
        if _page_key(link) in seen:
            continue
        seen.add(_page_key(link))
        try:
            page = _read_page(reader, link)
        except (requests.RequestException, FetchError, UrlError) as e:
            if link not in guessed:  # a guessed address that doesn't exist is not a failure
                result["failed_pages"].append({"url": link, "error": _friendly_error(e)[:160]})
            continue
        if _host(page["url"]) != _host(result["final_url"]):
            continue  # the link led to another website
        seen.add(_page_key(page["url"]))
        fingerprint = hashlib.sha1(page["text"].encode()).hexdigest()
        if fingerprint in fingerprints:
            continue
        fingerprints.add(fingerprint)
        pages.append(page)
        for more in _related_links(result["final_url"], page["_links"]):
            if _page_key(more) not in seen and more not in candidates:
                candidates.append(more)

    emails, phones = [], []
    for p in pages:
        emails += clean_emails(p.pop("_emails"))
        phones += p.pop("_phones")
        p.pop("_links", None)
    result["pages"] = pages
    result["emails"] = rank_emails(list(dict.fromkeys(emails)), result["final_url"])[:10]
    result["phones"] = list(dict.fromkeys(x for x in phones if x))[:5]
    result["site_name"] = first["site_name"] or re.split(r"\s[|\-–—:]\s", first["title"])[0].strip()
    result["text_chars"] = sum(len(p["text"]) for p in pages)
    result["unread_pages"] = [c for c in candidates if c not in guessed and _page_key(c) not in seen][:20]
    if first.get("render_error"):
        result["error"] = first["render_error"]
    logger.info("Read %s: %s page(s), %s characters, %s email(s)", result["final_url"], len(pages),
                result["text_chars"], len(result["emails"]))
    return result


def check_site(raw_url):
    """Open only the home page: is this website reachable, and where does it end up?"""
    out = {"url": raw_url, "final_url": raw_url, "reachable": False, "title": "", "error": ""}
    try:
        url = normalize_url(raw_url)
        final, html = _Reader().get(url)
        soup = BeautifulSoup(html[:200000], "html.parser")
        out.update(url=url, final_url=final, reachable=True,
                   title=soup.title.get_text(" ", strip=True)[:200] if soup.title else "")
    except (requests.RequestException, FetchError, UrlError) as exc:
        out["error"] = "The address does not open a web page." if str(exc) == "not a web page" else _friendly_error(exc)
    return out


def fetch_sites(urls, *, max_workers=MAX_CONCURRENT_SITES, progress=None, should_stop=None):
    """Fetch independent websites concurrently with a bounded worker pool."""
    results = [None] * len(urls)
    workers = max(1, min(int(max_workers or 1), MAX_CONCURRENT_SITES, len(urls) or 1))

    def read(url):
        if should_stop and should_stop():
            return _empty_result(url, "Stopped before this website was read.")
        return fetch_site(url)

    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="website-check") as pool:
        futures = {pool.submit(read, url): i for i, url in enumerate(urls)}
        completed = 0
        for future in as_completed(futures):
            index = futures[future]
            try:
                results[index] = future.result()
            except Exception as exc:  # isolate unexpected per-site exceptions
                results[index] = _empty_result(urls[index], _friendly_error(exc))
            completed += 1
            if progress:
                progress(completed, len(urls), results[index])
    return results


def page_block(page):
    """One page as shown to the AI."""
    lines = [f"SOURCE URL: {page.get('url', '')}", f"Title: {page.get('title', '')}",
             f"Description: {page.get('description', '')}", f"Headings: {' | '.join(page.get('headings', []))}"]
    if page.get("structured"):
        lines.append(f"Structured data: {' | '.join(page['structured'])}")
    if page.get("features"):
        lines.append(f"Features seen in the page code: {' | '.join(page['features'])}")
    return "\n".join(lines + [f"Page text: {page.get('text', '')}"]) + "\n"


def pages_block(site, limit):
    """The site's pages for a prompt; long pages are shortened evenly, never dropped."""
    pages = site.get("pages", [])
    blocks = [page_block(p) for p in pages]
    if sum(map(len, blocks)) > limit and blocks:
        share = limit // len(blocks)
        spare = sum(max(0, share - len(b)) for b in blocks)
        long_pages = sum(len(b) > share for b in blocks) or 1
        blocks = [b if len(b) <= share else b[:share + spare // long_pages] + "\n" for b in blocks]
    return "\n".join(blocks)


def page_texts(site):
    """{page url: all its text}, for checking quotes."""
    return {str(p.get("url") or ""): corpus({"pages": [p]}) for p in site.get("pages") or [] if p.get("url")}


def corpus(site):
    """All text the AI was shown (used to verify its quotes)."""
    parts = []
    for p in site.get("pages", []):
        parts += [p.get("title", ""), p.get("description", ""), " ".join(p.get("headings", [])),
                  " ".join(p.get("structured", [])), " ".join(p.get("features", [])), p.get("text", "")]
    return " ".join(parts)
