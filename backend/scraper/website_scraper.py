import requests
from config.settings import settings
from scraper import website_analyzer


class WebsiteScraper:
    def __init__(self):
        self.s = requests.Session()
        self.s.headers["User-Agent"] = settings.user_agent

    def scrape(self, website):
        """Readable facts of a website, or {"error": reason} when it can't be read."""
        try:
            site = website_analyzer.fetch_site(website, session=self.s)
        except website_analyzer.UrlError as exc:
            return {"error": str(exc)}
        if not site["reachable"] or not site["pages"]:
            return {"error": site["error"] or "The website could not be read."}
        home = site["pages"][0]
        headings = [heading for page in site["pages"] for heading in page.get("headings") or []]
        return {"title": home["title"], "description": home["description"],
                "services": ", ".join(dict.fromkeys(headings))[:1000], "url": site["final_url"]}

    def enrich(self, website):
        # Reuse the richer crawler used by Website Outreach: it follows actual
        # same-site contact/about links, honors the page limit, and filters
        # placeholder addresses consistently.
        site = website_analyzer.fetch_site(website, session=self.s)
        emails = website_analyzer.clean_emails(site.get("emails") or [])
        phones = site.get("phones") or []
        headings = [heading for page in site.get("pages") or [] for heading in page.get("headings") or []]
        candidates = list(dict.fromkeys(emails))
        return {
            "email": candidates[0] if candidates else "",
            "emails": candidates,
            "phone": phones[0] if phones else "",
            "services": ", ".join(dict.fromkeys(headings))[:1000],
        }
