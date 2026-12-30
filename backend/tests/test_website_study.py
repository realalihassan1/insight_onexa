"""
Website discovery -> reading -> study -> email -> queue.

Search providers, the AI and SMTP are simulated; prospect websites are real
local web servers; the database, API and queue code are the real ones.
"""

import json
import os
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

os.environ.setdefault("AUTH_ENABLED", "false")
os.environ["EMAIL_MX_CHECK"] = "false"
os.environ["SCRAPER_PAGE_DELAY_SECONDS"] = "0.001"

from tests import fakes

fakes.ensure_genai_importable()

import campaign_queue
import database.db as db
import outreach
import outreach_workflows as wf
from ai import business_research, prospect_assessment
from api import jobs
from config.settings import settings
from database import outreach_db as odb
from discovery import web_discovery as wd
from enrichment import email_verifier
from mailer import accounts
from scraper import website_analyzer as wa


def serve(pages):
    """pages: path -> html | (status, headers, body)."""
    hits = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            hits.append(self.path)
            page = pages.get(self.path.rstrip("/") or "/", (404, {}, ""))
            status, headers, body = page if isinstance(page, tuple) else (200, {}, page)
            self.send_response(status)
            for key, value in {"Content-Type": "text/html; charset=utf-8", **headers}.items():
                self.send_header(key, value)
            self.end_headers()
            self.wfile.write(body.encode())

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_port}", hits


class Base(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory(ignore_cleanup_errors=True)
        self.previous_db, db.DB = db.DB, Path(self.temp.name) / "study.sqlite3"
        self.allowed, wa.ALLOW_PRIVATE_HOSTS = wa.ALLOW_PRIVATE_HOSTS, True
        db.init_db()
        db.init_email_log()
        odb.init_outreach()
        campaign_queue._stop.clear()
        self.account = odb.insert_account({
            "label": "Test", "source": "db", "provider": "custom", "from_email": "sender@ours.test", "from_name": "Sam",
            "smtp_host": "127.0.0.1", "smtp_port": 1, "security": "none", "username": "sender@ours.test",
            "password_enc": __import__("utils.secret_box", fromlist=["x"]).encrypt("pw"), "is_active": 1, "is_default": 1,
            "daily_limit": 50, "min_delay_seconds": 0, "warmup_enabled": 0})

    def tearDown(self):
        db.DB, wa.ALLOW_PRIVATE_HOSTS = self.previous_db, self.allowed
        self.temp.cleanup()

    def site(self, pages):
        server, base, hits = serve(pages)
        self.addCleanup(server.shutdown)
        return base, hits


TEXT = "Bright Dental treats families in Lahore. " * 12


# ------------------------------------------------------------------ reading
class ReaderTests(Base):
    def test_reads_useful_pages_once_and_stays_on_the_site(self):
        base, hits = self.site({
            "/": f"<title>Bright Dental | Lahore</title><p>{TEXT}</p><a href='/about'>a</a><a href='/about/'>a2</a><a href='/about?x=1'>a3</a>"
                 "<a href='/services'>s</a><a href='/contact'>c</a><a href='/privacy-policy'>p</a><a href='https://elsewhere.example/about'>x</a>"
                 "<a href='/services/copy'>dup</a>",
            "/about": "<p>About our dentists</p>", "/services": "<h2>Implants</h2>", "/services/copy": "<h2>Implants</h2>",
            "/contact": "<a href='mailto:jobs@bright.test'>j</a><a href='mailto:info@bright.test'>i</a><a href='tel:+92 42 111 222'>t</a>",
        })
        r = wa.fetch_site(base)
        paths = [p["url"].removeprefix(base) for p in r["pages"]]
        self.assertEqual(paths, ["", "/contact", "/about", "/services"])
        self.assertEqual(sum(h.startswith("/about") for h in hits), 1)
        self.assertNotIn("/privacy-policy", hits)
        self.assertEqual(r["emails"][0], "info@bright.test")
        self.assertIn("+92 42 111 222", r["phones"])

    def test_page_limit(self):
        base, _ = self.site({"/": TEXT + "".join(f"<a href='/services/{i}'>s</a>" for i in range(30)),
                             **{f"/services/{i}": f"service number {i}" for i in range(30)}})
        self.assertEqual(len(wa.fetch_site(base, max_pages=4)["pages"]), 4)

    def test_robots_rules_are_followed(self):
        base, hits = self.site({"/robots.txt": (200, {"Content-Type": "text/plain"}, "User-agent: *\nDisallow: /services"),
                                "/": TEXT + "<a href='/services'>s</a><a href='/about'>a</a><a href='/contact'>c</a>",
                                "/about": "about", "/services": "hidden", "/contact": "contact"})
        r = wa.fetch_site(base)
        self.assertNotIn("/services", hits)
        self.assertIn("robots.txt", r["failed_pages"][0]["error"])
        closed, _ = self.site({"/robots.txt": (200, {"Content-Type": "text/plain"}, "User-agent: *\nDisallow: /"), "/": TEXT})
        r = wa.fetch_site(closed)
        self.assertFalse(r["reachable"])
        self.assertIn("robots.txt", r["error"])

    def test_redirect_to_private_address_is_refused(self):
        inner, inner_hits = self.site({"/": "secret"})
        base, _ = self.site({"/": (302, {"Location": inner + "/"}, "")})
        port = int(base.rsplit(":", 1)[1])
        real = wa._check_public

        def check(url):  # treat only the first server as public
            if f":{port}" not in url:
                wa.ALLOW_PRIVATE_HOSTS = False
            try:
                real(url)
            finally:
                wa.ALLOW_PRIVATE_HOSTS = True
        with patch.object(wa, "_check_public", check):
            r = wa.fetch_site(base)
        self.assertFalse(r["reachable"])
        self.assertIn("private network", r["error"])
        self.assertEqual(inner_hits, [])

    def test_errors_are_specific(self):
        refused, _ = self.site({"/": (403, {}, "no")})
        self.assertIn("refused automated access", wa.fetch_site(refused)["error"])
        broken, hits = self.site({"/": (503, {}, "busy")})
        self.assertIn("HTTP 503", wa.fetch_site(broken)["error"])
        self.assertEqual(hits.count("/"), 2)  # one retry
        pdf, _ = self.site({"/": (200, {"Content-Type": "application/pdf"}, "x")})
        self.assertIn("does not open a web page", wa.fetch_site(pdf)["error"])

    def test_javascript_page_is_rendered_and_missing_browser_is_reported(self):
        from scraper import browser_renderer as br
        base, _ = self.site({"/": "<div id='root'></div><script src='/app.js'></script>"})
        with patch.object(br, "render", return_value=(base + "/", f"<h1>Rendered</h1><p>{TEXT}</p>")):
            r = wa.fetch_site(base)
        self.assertTrue(r["pages"][0]["rendered"])
        self.assertGreater(r["text_chars"], 300)
        with patch.object(br, "render", side_effect=br.RenderError("no browser is installed")):
            r = wa.fetch_site(base)
        self.assertIn("no browser", r["error"])

    def test_email_domain_check(self):
        answers = {("dead.com", "MX"): {"Status": 3}, ("null.com", "MX"): {"Status": 0, "Answer": [{"type": 15, "data": "0 ."}]},
                   ("good.com", "MX"): {"Status": 0, "Answer": [{"type": 15, "data": "10 mx.good.com."}]}}
        email_verifier._cache.clear()
        object.__setattr__(settings, "email_mx_check", True)
        try:
            with patch.object(email_verifier, "_dns", side_effect=lambda n, k: answers[(n, k)]):
                self.assertEqual([email_verifier.check(f"a@{d}.com") for d in ("dead", "null", "good")], ["NO_MAIL_SERVER", "NO_MAIL_SERVER", "VALID"])
                self.assertEqual(wf._best_email({"emails": ["a@dead.com", "a@good.com"]}), ("a@good.com", "VALID"))
            with patch.object(email_verifier, "_dns", side_effect=email_verifier.requests.ConnectionError):
                self.assertEqual(email_verifier.check("a@unknown.com"), "VALID")  # DNS down says nothing about the address
        finally:
            object.__setattr__(settings, "email_mx_check", False)
            email_verifier._cache.clear()


# ------------------------------------------------------------------ evidence
class EvidenceTests(unittest.TestCase):
    site = {"url": "https://a.com", "final_url": "https://a.com/", "reachable": True,
            "pages": [{"url": "https://a.com/", "title": "", "description": "", "headings": [], "text": "We\u2019re open 7 days  a week"}]}

    def kept(self, finding, source):
        raw = {"evidence": [{"finding": finding, "source": source, "evidence_type": "verified_fact"}]}
        return len(business_research.verify(raw, self.site)["evidence"])

    def test_only_meaningless_differences_are_ignored(self):
        self.assertEqual(self.kept("We're open 7 days a week", "http://www.a.com"), 1)
        self.assertEqual(self.kept("We're open 6 days a week", "https://a.com/"), 0)
        self.assertEqual(self.kept("We're open 7 days a week", "https://a.com/about"), 0)

    def test_every_accepted_source_is_named_in_prompt_3(self):
        prompt = prospect_assessment.build_prompt({}, {}, ["https://a.com/"])
        for label in (*prospect_assessment.SOURCE_LABELS, "https://a.com/"):
            self.assertIn(f'"{label}"', prompt)

    def test_paraphrase_is_not_presented_as_verified(self):
        raw = {"prospect_suitability": "suitable", "suitability_score": 70, "rationale": "r", "unknowns": [], "research_complete": True,
               "opportunity_assessments": [{"opportunity": "booking Automation", "score": 70, "decision": "pursue", "evidence": []}],
               "selected_services": [{"service_id": "2", "reason": "r", "supporting_opportunities": ["Booking automation"]}],
               "decision_evidence": [{"finding": "Patients must phone", "source": "PROMPT 1 BUSINESS RESEARCH", "evidence_type": "verified_fact"}]}
        out = prospect_assessment.verify(raw, {"business_identity": {"business_name": "A"}},
                                         {"automation": {"opportunities": [{"opportunity": "Booking automation"}]}}, set(prospect_assessment.SOURCE_LABELS))
        self.assertEqual(out["decision_evidence"], [{"finding": "Patients must phone", "source": "Prompt 1 research", "evidence_type": "reasonable_possibility"}])
        self.assertEqual(out["selected_services"][0]["supporting_opportunities"], ["Booking automation"])
        with self.assertRaises(ValueError):
            prospect_assessment.verify({**raw, "decision_evidence": [{**raw["decision_evidence"][0], "source": "my own knowledge"}]},
                                       {"business_identity": {"business_name": "A"}}, {"automation": {"opportunities": [{"opportunity": "Booking automation"}]}},
                                       set(prospect_assessment.SOURCE_LABELS))


# ------------------------------------------------------------------ discovery
class Answer:
    def __init__(self, status, data):
        self.status_code, self._data = status, data

    def json(self):
        return self._data


class DiscoveryTests(Base):
    def setUp(self):
        super().setUp()
        self.keys = settings.google_places_api_key, settings.serper_api_key
        self.set_keys("places-secret", "")

    def tearDown(self):
        self.set_keys(*self.keys)
        super().tearDown()

    def set_keys(self, places, serper):
        object.__setattr__(settings, "google_places_api_key", places)
        object.__setattr__(settings, "serper_api_key", serper)

    def search(self, post, check=None, **kw):
        check = check or (lambda url: {"url": url, "final_url": url, "reachable": True, "title": "", "error": ""})
        with patch.object(wd.requests, "post", side_effect=post) as p, patch.object(wa, "check_site", side_effect=check), patch.object(wd.time, "sleep"):
            result = wd.search(kw.pop("keyword", "Dental Clinics"), kw.pop("location", "Lahore, Pakistan"), **kw)
        return result, p.call_args_list

    def test_places_follows_pages_filters_and_dedupes(self):
        place = lambda url, name="Clinic", **kw: {"displayName": {"text": name}, "websiteUri": url, "formattedAddress": "Mall Rd, Lahore, Pakistan", **kw}
        pages = {None: {"places": [place("https://smile.pk/?utm=google", "Smile Dental Clinic"), place("https://www.facebook.com/x"), place(""),
                                   place("https://closed.pk", businessStatus="CLOSED_PERMANENTLY")], "nextPageToken": "t2"},
                 "t2": {"places": [place("http://www.smile.pk/lahore"), place("https://pearl.pk/home", "Pearl Dental"), place("https://dead.pk"), place("https://moved.pk")]}}

        def check(url):
            return {"url": url, "final_url": "https://smile.pk/" if "moved" in url else url, "reachable": "dead" not in url, "title": "", "error": "gone"}
        r, calls = self.search(lambda *a, **k: Answer(200, pages[k["json"].get("pageToken")]), check, limit=10)
        self.assertEqual([x["url"] for x in r["results"]], ["https://smile.pk/", "https://pearl.pk/"])
        self.assertEqual(len(calls), 2)
        self.assertIn("places.websiteUri", calls[0].kwargs["headers"]["X-Goog-FieldMask"])
        self.assertEqual(calls[0].kwargs["json"]["textQuery"], "Dental Clinics in Lahore, Pakistan")
        reasons = " ".join(e["reason"] for e in r["excluded"])
        for expected in ("social network", "no website listed", "permanently closed", "duplicate website", "redirects to another site"):
            self.assertIn(expected, reasons)
        self.assertEqual(r["unreachable"][0]["url"], "https://dead.pk/")

    def test_serper_drops_directories_lists_and_unrelated_pages_and_respects_the_limit(self):
        self.set_keys("", "serper-secret")

        def post(url, headers, json, timeout):
            n = json["page"]
            return Answer(200, {"organic": [
                {"title": "Top 10 Dental Clinics in Lahore", "link": f"https://blog{n}.com/top", "snippet": "dental"},
                {"title": "Dentists", "link": "https://www.yelp.co.uk/lahore", "snippet": "dental"},
                {"title": "Used cars", "link": f"https://cars{n}.com", "snippet": "sedans"},
                {"title": f"Dental Care {n}", "link": f"https://dental{n}.com/services/implants?x=1", "snippet": "Dental clinic in Lahore"}]})
        r, calls = self.search(post, limit=3)
        self.assertEqual([x["url"] for x in r["results"]], [f"https://dental{n}.com/" for n in (1, 2, 3)])
        self.assertEqual(len(calls), 3)
        self.assertEqual({e["reason"] for e in r["excluded"]}, {"list or article page", "directory", "does not match the keyword"})

    def test_provider_errors_are_clear_and_never_show_the_key(self):
        with self.assertRaises(wd.DiscoveryError) as ctx:
            self.search(lambda *a, **k: Answer(403, {"error": {"message": "key places-secret blocked"}}))
        self.assertIn("not allowed", str(ctx.exception))
        self.assertNotIn("places-secret", str(ctx.exception))
        self.set_keys("", "")
        with self.assertRaises(wd.DiscoveryError) as ctx:
            self.search(None)
        self.assertIn("GOOGLE_PLACES_API_KEY or SERPER_API_KEY", str(ctx.exception))

    def test_partial_results_survive_a_later_error(self):
        answers = [Answer(200, {"places": [{"displayName": {"text": "Dental"}, "websiteUri": "https://one.pk"}], "nextPageToken": "x"}), Answer(429, {})]
        r, _ = self.search(lambda *a, **k: answers.pop(0))
        self.assertEqual(len(r["results"]), 1)
        self.assertIn("quota", r["warnings"][0])


# ------------------------------------------------------------------ study
def intelligence(suitability="suitable", evidence=True):
    fact = [{"finding": "Bright Dental treats families", "source": "https://x", "evidence_type": "verified_fact"}] if evidence else []
    names = ("prompt1_research", "prompt2_website_digital", "prompt2_automation", "prompt3_prospect_assessment")
    return {"research": {"business_identity": {"business_name": "Bright Dental", "industry": "Dental"}, "business_understanding": {}, "evidence": fact},
            "opportunities": {"automation": {"opportunities": [{"opportunity": "Booking", "basis": "b", "evidence": []}]}},
            "prospect_assessment": {"prospect_suitability": suitability, "suitability_score": 80, "rationale": "r", "decision_evidence": fact,
                                    "opportunity_assessments": [{"opportunity": "Booking", "score": 80, "decision": "pursue", "evidence": []}],
                                    "selected_services": [{"service_id": "2", "reason": "r", "supporting_opportunities": ["Booking"]}]},
            "stages": {n: {"status": "succeeded", "attempts": 1, "error": ""} for n in names}, "status": "complete", "error": ""}


def page_site(url, **extra):
    host = url.split("//")[1].strip("/")
    return {"url": url, "final_url": url, "reachable": True, "error": "", "pages": [{"url": url, "title": "T", "text": TEXT, "headings": []}],
            "failed_pages": [], "emails": [f"info@{host}"], "phones": [], "site_name": "S", "text_chars": 400, "unread_pages": [], **extra}


class Writer:
    def generate(self, prompt):
        return json.dumps({"subject": "Booking at Bright Dental", "body": "Hi team,\n\nYou treat families in Lahore. Would automating booking help?"})


class StudyTests(Base):
    def study(self, urls, run=None, fetch=None, ai=Writer(), **options):
        with patch.object(wa, "fetch_site", side_effect=fetch or (lambda u, **k: page_site(u))), \
                patch.object(wf.business_intelligence, "run", side_effect=run or (lambda *a, **k: intelligence())), \
                patch.object(outreach, "_ai_client", return_value=ai):
            return wf.process_website_batch(urls, options=options)

    def test_one_failing_website_does_not_stop_the_others(self):
        def run(_client, site, *a):
            if "bad" in site["url"]:
                raise RuntimeError("database is locked")
            return intelligence()
        r = self.study(["https://good1.com", "https://bad.com", "https://good2.com", "not a site"], run)
        self.assertEqual([x["status"] for x in r["results"]], ["QUALIFIED", "FAILED", "QUALIFIED", "FAILED"])
        self.assertIn("database is locked", r["results"][1]["error"])
        batch = wf.study_view(r["batch_id"])
        self.assertEqual((batch["status"], batch["processed"]), ("COMPLETED", 4))

    def test_writes_one_reviewable_personalised_email_and_stores_the_pages(self):
        r = self.study(["https://bright.com", "https://nofit.com"], lambda _c, s, *a: intelligence("suitable" if "bright" in s["url"] else "not_suitable"),
                       write_emails=True)
        self.assertEqual(r["drafted"], 1)
        item = wf.study_view(r["batch_id"])["items"][0]
        self.assertEqual((item["draft_status"], item["draft_subject"]), ("AWAITING_REVIEW", "Booking at Bright Dental"))
        draft = odb.get_draft(item["draft_id"])
        self.assertEqual((draft["recipient_email"], draft["sender_account_id"]), ("info@bright.com", self.account))
        self.assertIn("treats families", odb.website_pages(item["lead_id"])[0]["text"])
        again = self.study(["https://bright.com"], write_emails=True)
        self.assertEqual(again["results"][0]["open_draft"]["id"], draft["id"])  # not written twice

    def test_no_generic_email_when_the_ai_fails_or_nothing_is_verified(self):
        class Down:
            def generate(self, prompt):
                raise RuntimeError("quota")
        r = self.study(["https://a1.com"], ai=Down(), write_emails=True)
        self.assertEqual(r["results"][0]["status"], "QUALIFIED")
        self.assertIn("not written", r["results"][0]["note"])
        r2 = self.study(["https://a2.com"], lambda *a: intelligence(evidence=False), write_emails=True)
        self.assertIn("no finding could be checked", r2["results"][0]["note"])
        self.assertEqual(odb.list_drafts(), [])

    def test_two_addresses_of_one_website_make_one_lead(self):
        r = self.study(["https://old.com", "https://new.com"], fetch=lambda u, **k: page_site(u, final_url="https://new.com"))
        self.assertEqual(sorted(x["status"] for x in r["results"]), ["DUPLICATE", "QUALIFIED"])

    def test_analysis_runs_concurrently(self):
        # Every analysis waits until a second one is running at the same time.
        together = threading.Barrier(2, timeout=20)

        def paired(*a):
            together.wait()
            return intelligence()
        r = self.study([f"https://s{i}.com" for i in range(6)], paired)
        self.assertEqual({x["status"] for x in r["results"]}, {"QUALIFIED"})

    def test_reads_more_pages_before_asking_for_review(self):
        answers = [intelligence("needs_review"), intelligence()]
        reads = []

        def fetch(url, **k):
            reads.append(k.get("max_pages"))
            return page_site(url, unread_pages=["https://b.com/x"], text_chars=400 * len(reads))
        r = self.study(["https://b.com"], lambda *a: answers.pop(0), fetch)
        self.assertEqual(r["results"][0]["status"], "QUALIFIED")
        self.assertEqual(reads, [None, wa.MAX_PAGES * 2])

    def test_stop_keeps_finished_results_and_retry_continues(self):
        batch_id = "stop1"
        wf.create_study([f"https://c{i}.com" for i in range(8)], batch_id=batch_id)

        def run(*a):
            odb.cancel_website_batch(batch_id)
            return intelligence()
        with patch.object(wa, "fetch_site", side_effect=lambda u, **k: page_site(u)), patch.object(wf.business_intelligence, "run", side_effect=run), \
                patch.object(outreach, "_ai_client", return_value=Writer()):
            wf.run_study(batch_id)
        view = wf.study_view(batch_id)
        states = [i["status"] for i in view["items"]]
        self.assertEqual(view["status"], "CANCELLED")
        self.assertIn("CANCELLED", states)
        self.assertIn("QUALIFIED", states)
        self.assertTrue(set(states) <= {"CANCELLED", "QUALIFIED"}, states)
        odb.reopen_website_batch(batch_id)
        with patch.object(wa, "fetch_site", side_effect=lambda u, **k: page_site(u)), patch.object(wf.business_intelligence, "run", side_effect=lambda *a: intelligence()), \
                patch.object(outreach, "_ai_client", return_value=Writer()):
            wf.run_study(batch_id)
        view = wf.study_view(batch_id)
        self.assertEqual((view["status"], {i["status"] for i in view["items"]}), ("COMPLETED", {"QUALIFIED"}))

    def test_interrupted_study_resumes_without_repeating_finished_websites(self):
        batch_id = wf.create_study(["https://done.com", "https://left.com"])
        odb.update_website_batch_item(batch_id, 0, status="QUALIFIED")
        odb.update_website_batch_item(batch_id, 1, status="STUDYING")  # the process died here
        read = []
        with patch.object(wa, "fetch_site", side_effect=lambda u, **k: read.append(u) or page_site(u)), \
                patch.object(wf.business_intelligence, "run", side_effect=lambda *a: intelligence()), patch.object(outreach, "_ai_client", return_value=Writer()):
            job = wf.resume_interrupted_studies()
            deadline = time.monotonic() + 10
            while jobs.get_job(job["id"])["status"] in ("queued", "running") and time.monotonic() < deadline:
                time.sleep(0.02)
        self.assertEqual(read, ["https://left.com"])
        self.assertEqual(odb.get_website_batch(batch_id)["status"], "COMPLETED")


# ------------------------------------------------------------------ queue
class QueueTests(Base):
    def draft(self, email, cid, status=odb.APPROVED):
        return odb.create_draft({"recipient_email": email, "business_name": "B", "subject": "Hello", "body": "Hi team,\n\nText.", "status": status,
                                 "campaign_id": cid, "sender_account_id": self.account, "source": "ai"})

    def job(self, cid, draft_id):
        return next(j for j in odb.campaign_queue_detail(cid)["jobs"] if j["draft_id"] == draft_id)

    def test_cancelling_website_outreach_does_not_block_later_emails(self):
        cid = odb.standing_campaign("website")["id"]
        first = self.draft("one@co.test", cid)
        odb.queue_campaign(cid, True)
        odb.cancel_campaign_queue(cid)
        self.assertEqual(odb.get_draft(first["id"])["status"], odb.CANCELLED)
        second = self.draft("two@co.test", cid)
        self.assertEqual(odb.queue_selected_drafts([second["id"]], True)["queued_draft_ids"], [second["id"]])
        self.assertEqual(odb.claim_queue_job()["draft_id"], second["id"])
        named = odb.create_campaign("Named")["id"]
        self.draft("x@co.test", named)
        odb.cancel_campaign_queue(named)
        with self.assertRaises(ValueError):
            odb.queue_campaign(named, True)

    def test_reopened_and_replacement_emails_can_be_queued_but_never_twice(self):
        cid = odb.create_campaign("Q")["id"]
        a = self.draft("a@co.test", cid)
        odb.queue_campaign(cid, True)
        odb.cancel_draft(a["id"])
        odb.update_draft(a["id"], {"status": odb.APPROVED})
        self.assertEqual(odb.queue_selected_drafts([a["id"]], True)["queued_draft_ids"], [a["id"]])
        other = self.draft("A@co.test", cid)
        r = odb.queue_selected_drafts([other["id"]], True)
        self.assertEqual(r["queued_draft_ids"], [])
        self.assertIn("already queued", r["skipped"][0]["reason"])
        job = odb.claim_queue_job()
        odb.finish_queue_job(job["id"], job["claim_token"], "FAILED", "x")
        odb.update_draft(a["id"], {"status": odb.FAILED})
        self.assertEqual(odb.queue_selected_drafts([other["id"]], True)["queued_draft_ids"], [other["id"]])
        job = odb.claim_queue_job()
        odb.finish_queue_job(job["id"], job["claim_token"], "ACCEPTED", accepted=True)
        third = self.draft("a@co.test", cid)
        self.assertIn("already emailed", odb.queue_selected_drafts([third["id"]], True)["skipped"][0]["reason"])

    def test_waiting_worker_keeps_its_claim_and_sent_is_never_shown_as_failed(self):
        cid = odb.create_campaign("H")["id"]
        d = self.draft("h@co.test", cid)
        odb.queue_campaign(cid, True)
        job = odb.claim_queue_job()
        with odb.con() as c:
            c.execute("UPDATE campaign_queue_jobs SET claimed_at='2020-01-01T00:00:00+00:00'")
            c.commit()
        with patch.object(campaign_queue, "HEARTBEAT_SECONDS", 0.02), campaign_queue._heartbeat(lambda: odb.touch_queue_job(job["id"], job["claim_token"])):
            time.sleep(0.3)
            odb.recover_queue_jobs()
            self.assertIsNone(odb.claim_queue_job())
        # Even when a claim was lost, an accepted email is recorded as accepted.
        with odb.con() as c:
            c.execute("UPDATE campaign_queue_jobs SET claim_token=NULL,status='FAILED',error='lost'")
            c.commit()
        self.assertTrue(odb.finish_queue_job(job["id"], job["claim_token"], "ACCEPTED", accepted=True))
        self.assertEqual(self.job(cid, d["id"])["status"], "ACCEPTED")

    def test_worker_that_lost_its_claim_does_not_send(self):
        cid = odb.create_campaign("L")["id"]
        self.draft("l@co.test", cid)
        odb.queue_campaign(cid, True)
        job = odb.claim_queue_job()
        with patch.object(odb, "touch_queue_job", return_value=False), patch.object(outreach, "send_drafts") as send:
            campaign_queue._process(job)
        send.assert_not_called()

    def test_accepted_email_is_recorded_even_if_bookkeeping_fails_afterwards(self):
        cid = odb.create_campaign("K")["id"]
        d = self.draft("k@co.test", cid)
        odb.queue_campaign(cid, False)

        def send(ids, dry):
            odb.update_draft(ids[0], {"status": odb.SENT})
            raise RuntimeError("disk full")
        with patch.object(outreach, "send_drafts", side_effect=send):
            campaign_queue._process(odb.claim_queue_job())
        self.assertEqual(self.job(cid, d["id"])["status"], "ACCEPTED")

    def test_unreviewed_campaign_is_not_shown_as_completed(self):
        c = odb.create_campaign_execution("Camp", {"lead_ids": [1]})
        run = odb.claim_campaign_execution()
        self.draft("r@co.test", c["id"], odb.AWAITING_REVIEW)
        odb.finish_campaign_execution(c["id"], run["claim_token"], "COMPLETED")
        for _ in range(2):
            self.assertEqual(odb.campaign_queue_detail(c["id"])["status"], "AWAITING_REVIEW")

    def test_abandoned_preparation_is_recovered(self):
        c = odb.create_campaign_execution("Camp", {"lead_ids": [1]})
        odb.claim_campaign_execution()
        with odb.con() as k:
            k.execute("UPDATE campaign_execution_jobs SET updated_at='2020-01-01T00:00:00+00:00'")
            k.commit()
        odb.recover_campaign_executions()
        self.assertEqual(odb.claim_campaign_execution()["campaign_id"], c["id"])

    def test_waiting_for_a_limit_does_not_use_up_attempts(self):
        cid = odb.create_campaign("Lim")["id"]
        d = self.draft("lim@co.test", cid)
        odb.queue_campaign(cid, True)
        for _ in range(campaign_queue.MAX_ATTEMPTS + 2):
            with odb.con() as c:
                c.execute("UPDATE campaign_queue_jobs SET available_at='2020-01-01T00:00:00+00:00'")
                c.commit()
            blocked = {"results": [], "skipped": [{"draft_id": d["id"], "reason": "Daily limit reached (7 today)."}]}
            with patch.object(outreach, "send_drafts", return_value=blocked):
                campaign_queue._process(odb.claim_queue_job())
        job = self.job(cid, d["id"])
        self.assertEqual((job["status"], job["attempts"]), ("RETRYING", 0))

    def test_named_campaign_from_website_emails(self):
        cid = odb.standing_campaign("website")["id"]
        a, b, c = self.draft("a@x.test", cid), self.draft("b@x.test", cid, odb.AWAITING_REVIEW), self.draft("a@x.test", cid)
        r = odb.create_campaign_from_drafts("Lahore dentists", [a["id"], b["id"], c["id"]])
        self.assertEqual(r["draft_ids"], [a["id"], b["id"]])
        self.assertEqual((r["campaign"]["name"], r["campaign"]["status"], r["campaign"]["jobs_total"]), ("Lahore dentists", "AWAITING_REVIEW", 0))
        queued = odb.queue_selected_drafts([a["id"], b["id"]], True)
        self.assertEqual(queued["queued_draft_ids"], [a["id"]])  # unapproved email is refused
        with self.assertRaises(ValueError):
            odb.create_campaign_from_drafts("Again", [a["id"]])  # already queued


class SendTests(Base):
    """Approved email -> queue workers -> the shared SMTP code -> a local mail server."""

    def test_pause_resume_send_and_permanent_failure(self):
        sink = fakes.SMTPSink()
        odb.update_account_row(self.account, {"smtp_port": sink.port})
        cid = odb.standing_campaign("website")["id"]
        make = lambda email: odb.create_draft({
            "lead_id": db.insert_lead({"business_name": "Bright Dental", "email": email, "email_status": "VALID", "lead_status": "QUALIFIED"}),
            "recipient_email": email, "business_name": "Bright Dental", "subject": "Booking at Bright Dental", "status": odb.APPROVED,
            "body": "Hi Bright Dental team,\n\nYou treat families in Lahore. Would it help to talk about booking?\n\nBest regards,\nSam",
            "campaign_id": cid, "sender_account_id": self.account, "source": "ai", "context": {"kind": "website"}})
        first, second = make("info@bright.test"), make("info@pearl.test")
        refused = make("bounce@gone.test")
        odb.queue_selected_drafts([first["id"], second["id"], refused["id"]], False)
        odb.pause_campaign(cid, "wait")
        with patch.object(campaign_queue, "SEND_RATE_PER_SECOND", 1000.0), patch.object(campaign_queue, "POLL_SECONDS", 0.05):
            campaign_queue.start_workers()
            try:
                time.sleep(0.5)
                self.assertEqual(sink.messages, [])  # paused: nothing leaves
                odb.resume_campaign(cid)
                deadline = time.monotonic() + 25
                while time.monotonic() < deadline and odb.campaign_queue_detail(cid)["processed"] < 3:
                    time.sleep(0.1)
            finally:
                campaign_queue.stop_workers()
                campaign_queue._stop.clear()
        detail = odb.campaign_queue_detail(cid)
        self.assertEqual((detail["accepted"], detail["status"]), (2, "COMPLETED_WITH_ERRORS"), detail["jobs"])
        failed = next(j for j in detail["jobs"] if j["draft_id"] == refused["id"])
        self.assertEqual((failed["status"], failed["attempts"]), ("FAILED", 1))  # permanent: not retried
        self.assertIn("No such user", failed["error"])
        self.assertEqual(len(sink.messages), 2)
        self.assertEqual(odb.get_draft(first["id"])["status"], odb.SENT)
        self.assertEqual(odb.queue_selected_drafts([first["id"]], False)["queued_draft_ids"], [])  # sent emails can't be re-queued


if __name__ == "__main__":
    unittest.main()
