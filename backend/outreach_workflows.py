"""
The two manual email workflows. They are separate on purpose:

Website-Based Smart Outreach
    URL -> read the public website -> AI relevance decision with verified
    evidence -> (only if relevant, or if a team member overrides) a
    context-based email draft.

Manual Email Generator
    email address (+ optional details) -> a GENERAL introduction to US
    Archit. No website, no qualification, nothing assumed about the
    recipient.

Both reuse the existing data instead of parallel systems:
* the company / address is one row in `leads` (found again by website
  domain or email address, never duplicated), so the do-not-email list,
  contact history and "already emailed" checks keep working;
* the email is a normal row in `email_drafts` (edit, regenerate, preview,
  send exactly like campaign emails), in the standing campaign of its
  workflow (WEBSITE-OUTREACH or MANUAL-EMAILS).

The AI qualification (decision) is stored on the lead (ai_analysis) and is
independent of the email status (draft status). A manual override is
stored next to the AI's decision, never instead of it.
"""

import json
import logging
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

import outreach
from ai import business_intelligence, service_knowledge
from ai.email_generator import MANUAL_PURPOSES, TONES
from ai.recipient_strategy import suggest_from_evidence
from config.settings import settings
from database import outreach_db as odb
from database.db import (
    find_lead_by_email,
    find_lead_by_website,
    get_by_ids,
    get_website_analyzed,
    insert_lead,
    site_key,
    update_lead_fields,
)
from enrichment.email_verifier import check as check_address, validate
from mailer import accounts
from outreach import OutreachError
from scraper import website_analyzer
from utils.helpers import now_iso

logger = logging.getLogger(__name__)
_save_lock = threading.Lock()  # two addresses of one company must not create two leads
LEAD_STATUS = {"suitable": "QUALIFIED", "not_suitable": "REJECTED", "needs_review": "REVIEW"}


def _lead(lead_id):
    rows = get_by_ids([int(lead_id)])
    if not rows:
        raise LookupError("Lead not found.")
    return rows[0]


def _analysis(lead):
    a = lead.get("ai_analysis")
    if isinstance(a, str):
        try:
            a = json.loads(a or "{}")
        except ValueError:
            a = {}
    if not isinstance(a, dict) or a.get("workflow") not in {"website", "business_research_intelligence"}:
        raise OutreachError("This company has not been analysed with Website-Based Smart Outreach.")
    if a.get("workflow") == "business_research_intelligence":
        return a
    # Historical analyses are retained and adapted for display. They are not
    # treated as if Prompt 2/3 had run, so new email drafts still need a fresh
    # complete assessment.
    site = a.get("site") or {}
    status = "available" if site.get("reachable") else "inaccessible" if site.get("url") else "unknown"
    research = {
        "business_identity": {"business_name": a.get("company_name", ""), "industry": a.get("business_type", ""),
                              "business_model": "", "location": "", "website_status": status},
        "business_understanding": {"description": a.get("explanation", ""), "main_services": a.get("services_offered", []),
                                   "target_customers": [a.get("target_customers")] if a.get("target_customers") else [], "service_area": []},
        "digital_presence": {"website_url": site.get("final_url") or site.get("url", ""), "website_features": [],
                             "customer_interaction_features": [], "observed_limitations": []},
        "technology_research": {"observable_processes": [], "potential_technology_opportunities": [],
                                 "unknown_information": [a.get("missing_information")] if a.get("missing_information") else []},
        "evidence": [{"finding": item.get("quote", ""), "source": item.get("url", ""), "evidence_type": "verified_fact"}
                     for item in a.get("evidence", []) if isinstance(item, dict) and item.get("quote")],
        "research_quality": {"confidence": a.get("confidence", "low"), "missing_information": [],
                             "research_complete": bool(site.get("reachable") and a.get("confidence") in {"high", "medium"})},
    }
    legacy_suitability = {"relevant": "suitable", "not_relevant": "not_suitable"}.get(a.get("decision"), "needs_review")
    services = []
    if a.get("recommended_service_id"):
        services.append({"service_id": str(a["recommended_service_id"]), "reason": a.get("service_fit_reason", ""),
                         "supporting_opportunities": []})
    return {
        "workflow": "business_research_intelligence", "version": 0, "analyzed_at": a.get("analyzed_at", ""),
        "site": site, "research": research, "opportunities": None,
        "prospect_assessment": {"prospect_suitability": legacy_suitability, "suitability_score": 0,
                                "rationale": a.get("explanation", ""), "opportunity_assessments": [],
                                "selected_services": services, "unknowns": [], "decision_evidence": research["evidence"],
                                "research_complete": False},
        "stages": {"prompt1_research": {"status": "legacy", "attempts": 0, "error": "Historical analysis; Prompts 2 and 3 have not run."},
                   "prompt2_website_digital": {"status": "legacy", "attempts": 0, "error": ""},
                   "prompt2_automation": {"status": "legacy", "attempts": 0, "error": ""},
                   "prompt3_prospect_assessment": {"status": "legacy", "attempts": 0, "error": ""}},
        "status": "legacy", "error": "", "manual_override": a.get("override"), "legacy_analysis": a,
        "user_notes": a.get("user_notes", ""),
    }


def _check_tone(tone):
    if tone and tone not in TONES:
        raise OutreachError(f"Tone must be one of: {', '.join(TONES)}.")
    return tone or ""


def _check_email(email):
    e = str(email or "").strip().lower()
    if validate(e) != "VALID":
        raise OutreachError("Enter a valid recipient email address (name@company.com).")
    domain = e.split("@", 1)[1]
    if domain in outreach.PLACEHOLDER_DOMAINS:
        raise OutreachError(f"{e} looks like a placeholder address, not a real recipient.")
    sup = odb.is_suppressed(e)
    if sup:
        raise OutreachError(f"{e} is on the do-not-email list ({sup['value']}).")
    return e


def _check_service(service_id, required=False):
    sid = str(service_id or "").strip()
    if not sid:
        if required:
            raise OutreachError("Choose the ONEXA service to offer.")
        return "", ""
    s = service_knowledge.get(sid)
    if not s:
        raise OutreachError("Unknown service.")
    return sid, s["category"]


def _account(sender_account_id):
    if sender_account_id:
        accounts.get_account(int(sender_account_id), with_events=False)  # raises if unknown
        return int(sender_account_id)
    return accounts.default_account_id()


def _open_draft(lead_id):
    d = odb.active_draft_for_lead(lead_id)
    return {"id": d["id"], "status": d["status"]} if d else None


def _business_context(lead):
    if not lead:
        return {}
    location = ", ".join(str(lead.get(key) or "").strip() for key in ("city", "state", "country")
                          if str(lead.get(key) or "").strip())
    return {key: value for key, value in {
        "business_name": lead.get("business_name"), "industry": lead.get("industry"),
        "business_description": lead.get("description"), "location": location,
        "email": lead.get("email"), "phone": lead.get("phone"), "website": lead.get("website"),
        "directory_source": lead.get("source"),
    }.items() if str(value or "").strip()}


def _public_result(lead, wrapper):
    return {
        "lead": lead,
        "analysis": wrapper.get("research", {}),
        "intelligence": {key: wrapper.get(key) for key in (
            "version", "opportunities", "prospect_assessment", "stages", "status", "error", "manual_override", "legacy_analysis"
        )},
        "site": wrapper.get("site", {}),
        "analyzed_at": wrapper.get("analyzed_at", ""),
        "open_draft": _open_draft(lead["id"]),
    }


def _site_metadata(site):
    return {
        "url": site.get("url", ""), "final_url": site.get("final_url") or site.get("url", ""),
        "reachable": bool(site.get("reachable")), "fetch_error": site.get("error", ""),
        "pages": [{"url": page.get("url", ""), "title": page.get("title", "")} for page in site.get("pages", [])],
        "failed_pages": site.get("failed_pages", []), "text_chars": site.get("text_chars", 0),
        "contacts": {"emails": site.get("emails", []), "phones": site.get("phones", [])},
        "rendered": any(page.get("rendered") for page in site.get("pages", [])),
    }


def _research(site, context, notes="", ai_factory=None):
    """
    Run Prompts 1-3 on a site. When the pages read so far don't settle the
    question and the site has more useful pages, read those too and try once more.
    Returns (site, result).
    """
    result = business_intelligence.run(outreach._ai_client(ai_factory), site, context, notes)
    suitability = (result.get("prospect_assessment") or {}).get("prospect_suitability")
    settled = result.get("status") == "complete" and suitability != "needs_review"
    if settled or not site.get("reachable") or not site.get("unread_pages") or result.get("research", {}).get("evidence") is None:
        return site, result
    logger.info("Reading more pages of %s before giving up on it", site.get("final_url"))
    deeper = website_analyzer.fetch_site(site["final_url"], max_pages=website_analyzer.MAX_PAGES * 2)
    if not deeper.get("reachable") or deeper["text_chars"] <= site["text_chars"]:
        return site, result
    deeper["url"] = site["url"]
    second = business_intelligence.run(outreach._ai_client(ai_factory), deeper, context, notes)
    return (deeper, second) if second.get("status") == "complete" or result.get("status") != "complete" else (site, result)


def _best_email(site):
    """(address, status): the first found address whose domain can receive mail."""
    first = None
    for email in (site.get("emails") or [])[:5]:
        status = check_address(email)
        if status == "VALID":
            return email, status
        first = first or (email, status)
    return first or ("", validate(""))


def _has_usable_email(lead):
    return bool(str(lead.get("email") or "").strip()) and str(lead.get("email_status") or "").upper() in ("VALID", "VERIFIED")


def _evidence_backed(a):
    """True when at least one finding was checked against a source, or comes from the team's own notes."""
    evidence = list((a.get("research") or {}).get("evidence") or [])
    for section in (a.get("opportunities") or {}).values():
        for item in (section or {}).get("opportunities") or []:
            evidence += item.get("evidence") or []
    return any(e.get("evidence_type") == "verified_fact" or e.get("source") == "User-provided notes"
               for e in evidence if isinstance(e, dict))


# ============================================================
# WEBSITE-BASED SMART OUTREACH
# ============================================================

def analyze_website(url, notes="", ai_factory=None, session=None):
    """Fetch a website, run Prompts 1-3, and save the staged analysis."""
    try:
        site = website_analyzer.fetch_site(url, session=session)
    except website_analyzer.UrlError as e:
        raise OutreachError(str(e))
    existing = find_lead_by_website(site.get("final_url")) or find_lead_by_website(site.get("url"))
    site, result = _research(site, _business_context(existing), notes, ai_factory)
    lead = _save_analysis(site, result, _business_context(existing), notes)
    return _public_result(lead, _analysis(lead))


def analyze_websites(urls, ai_factory=None, session_factory=None):
    """Analyze many submitted URLs independently; one bad site never aborts the batch."""
    results, seen = [], set()
    for raw in urls:
        raw = str(raw or "").strip()
        try:
            normalized = website_analyzer.normalize_url(raw)
        except website_analyzer.UrlError:
            normalized = str(raw or "").strip()
        key = site_key(normalized) or normalized.strip().lower()
        try:
            if key in seen:
                results.append({"url": normalized, "status": "duplicate", "error": "Duplicate website URL in this batch."})
                continue
            seen.add(key)
            session = session_factory() if session_factory else None
            try:
                site = website_analyzer.fetch_site(normalized, session=session)
            finally:
                if session is not None:
                    session.close()
            existing = find_lead_by_website(site.get("final_url")) or find_lead_by_website(site.get("url"))
            site, intelligence = _research(site, _business_context(existing), "", ai_factory)
            lead = _save_analysis(site, intelligence, _business_context(existing))
            result = _public_result(lead, _analysis(lead))
            results.append({"url": normalized, "status": "ok" if intelligence["status"] == "complete" else "review", **result})
        except website_analyzer.UrlError as exc:
            results.append({"url": raw, "status": "error", "error": str(exc)})
        except Exception as exc:  # independent websites should fail independently
            results.append({"url": raw, "status": "error", "error": str(exc)[:300] or type(exc).__name__})
    return {"results": results, "total": len(results),
            "completed": sum(1 for r in results if r.get("status") == "ok"),
            "needs_review": sum(1 for r in results if r.get("status") == "review")}


def process_website_batch(urls, *, source="manual", source_lead_ids=None, original_sources=None, source_campaign_ids=None,
                          source_statuses=None, progress=None, batch_id=None, options=None):
    """Save the submitted websites as one batch and study each of them."""
    batch_id = create_study(urls, source=source, source_lead_ids=source_lead_ids, original_sources=original_sources,
                            source_campaign_ids=source_campaign_ids, source_statuses=source_statuses,
                            batch_id=batch_id, options=options)
    return run_study(batch_id, progress=progress)


def create_study(urls, *, source="manual", source_lead_ids=None, original_sources=None, source_campaign_ids=None,
                 source_statuses=None, batch_id=None, options=None):
    """Persist a batch before any work starts, so nothing submitted can be lost. Returns its id."""
    columns = [list(source_lead_ids or []), list(original_sources or []), list(source_campaign_ids or []), list(source_statuses or [])]
    rows, seen = [], set()
    for i, raw in enumerate(urls):
        try:
            url = website_analyzer.normalize_url(raw)
        except website_analyzer.UrlError:
            url = str(raw or "").strip()  # reported as a failed row by run_study
        key = site_key(url) or url.lower()
        if key in seen:
            continue
        seen.add(key)
        lead_id, original, campaign, status = [column[i] if i < len(column) else default
                                               for column, default in zip(columns, (None, str(raw or ""), "", ""))]
        rows.append((url, lead_id, original, campaign, status))
    batch_id = batch_id or uuid.uuid4().hex[:16]
    odb.create_website_batch(batch_id, *([r[0] for r in rows], source), *([r[n] for r in rows] for n in (1, 2, 3, 4)), options=options)
    return batch_id


def run_study(batch_id, progress=None):
    """
    Study every unfinished website of a batch. Each website is independent:
    whatever goes wrong with one is recorded on its own row. Safe to call
    again after a restart; finished websites are not repeated.
    """
    batch = odb.get_website_batch(batch_id)
    if not batch:
        raise LookupError("Website batch not found.")
    options, items = batch["options"], batch["items"]
    results = {i["position"]: {"url": i["url"], "status": i["status"], "error": i["error"]}
               for i in items if i["status"] not in odb.WEBSITE_ITEM_OPEN}
    todo = {i["position"]: i for i in items if i["status"] in odb.WEBSITE_ITEM_OPEN}
    lock, finals = threading.Lock(), {}

    def stopped():
        return odb.website_batch_status(batch_id) == "CANCELLED"

    def save(position, status, **fields):
        for attempt in range(5):
            try:
                return odb.update_website_batch_item(batch_id, position, status=status, **fields)
            except Exception:  # e.g. the database is locked for a moment
                if attempt == 4:
                    raise
                time.sleep(0.5 * (attempt + 1))

    def finish(position, row):
        lead = row.get("lead") or {}
        save(position, row["status"], lead_id=lead.get("id"), email=lead.get("email", "") if row["status"] != "FAILED" else "",
             error=row.get("error", ""), note=row.get("note", ""), draft_id=(row.get("open_draft") or {}).get("id"))
        with lock:
            results[position] = row
            count = lambda *names: sum(r["status"] in names for r in results.values())
            if progress:
                progress(len(results), len(items), f"{len(results)}/{len(items)} studied · {count('QUALIFIED')} good fit · "
                         f"{count('REVIEW')} need review · {count('NO_EMAIL')} no email · {count('FAILED')} failed")

    def study(position, site):
        item = todo[position]
        if stopped():
            return
        try:
            final = site_key(site.get("final_url") or item["url"])
            with lock:
                first = finals.setdefault(final, position)
            if site.get("reachable") and first != position:
                row = {"url": item["url"], "status": "DUPLICATE", "error": f"Same website as {todo[first]['url']}."}
            else:
                save(position, "STUDYING")
                row = _study_site(item["url"], site, item["source_lead_id"], options)
        except Exception as exc:  # noqa: BLE001 - one website must never stop the others
            logger.exception("Studying %s failed", item["url"])
            row = {"url": item["url"], "status": "FAILED", "error": f"Study failed: {str(exc)[:300] or type(exc).__name__}"}
        finish(position, row)

    by_url = {}
    for position, item in todo.items():
        try:
            by_url[website_analyzer.normalize_url(item["url"])] = position
        except website_analyzer.UrlError as exc:
            finish(position, {"url": item["url"], "status": "FAILED", "error": str(exc)})
    for position in by_url.values():
        save(position, "READING")

    with ThreadPoolExecutor(max_workers=settings.study_concurrency, thread_name_prefix="website-study") as pool:
        futures = []

        def on_read(_current, _total, site):
            if site.get("url") in by_url:
                futures.append(pool.submit(study, by_url[site["url"]], site))

        if by_url:
            website_analyzer.fetch_sites(list(by_url), progress=on_read, should_stop=stopped)
        for future in futures:
            future.result()
    for position in by_url.values():
        if position not in results and not stopped():
            finish(position, {"url": todo[position]["url"], "status": "FAILED", "error": "Website processing failed."})

    rows = [results.get(i["position"], {"url": i["url"], "status": "CANCELLED", "error": "Stopped by user."}) for i in items]
    count = lambda status: sum(row["status"] == status for row in rows)
    return {"batch_id": batch_id, "results": rows, "total": len(rows), "processed": len(results),
            "qualified": count("QUALIFIED"), "no_email": count("NO_EMAIL"), "rejected": count("REJECTED"),
            "review": count("REVIEW"), "failed": count("FAILED"),
            "drafted": sum(bool(row.get("open_draft")) for row in rows)}


def _study_site(url, site, source_lead_id=None, options=None):
    """Research one website that was read, save the findings and (optionally) write its email."""
    options = options or {}
    known = _lead(source_lead_id) if source_lead_id is not None else (
        find_lead_by_website(site.get("final_url")) or find_lead_by_website(site.get("url")))
    context = _business_context(known)
    if not site.get("reachable"):
        row = {"url": url, "status": "FAILED", "error": site.get("error") or "The website could not be opened."}
        if source_lead_id is not None:
            # Directory details may still say something about this business.
            _, result = _research(site, context)
            lead = _save_analysis(site, result, context, existing_lead=known)
            row.update(lead=lead, analysis=result["research"], intelligence=result)
        return row

    site["emails"] = website_analyzer.clean_emails(site.get("emails") or [])
    site, result = _research(site, context)
    lead = _save_analysis(site, result, context, existing_lead=known)
    a = _analysis(lead)
    suitability, note = _effective_suitability(a), ""
    if result.get("status") != "complete":
        status = "REVIEW"
        note = result.get("error") or "The research could not be completed."
    elif suitability == "suitable":
        status = "QUALIFIED" if _has_usable_email(lead) else "NO_EMAIL"
        if status == "NO_EMAIL":
            note = (f"{lead['email']}: its domain does not accept email." if lead.get("email")
                    else "No email address was found on the website.")
    elif suitability == "not_suitable":
        status = "REJECTED"
    else:
        status, note = "REVIEW", "The website does not give enough information to decide."

    if status == "QUALIFIED" and options.get("write_emails"):
        try:
            if not _evidence_backed(a):
                raise OutreachError("no finding could be checked against the website. Review the research, then write it yourself.")
            create_verified_website_draft(lead["id"], options.get("tone", ""), options.get("instructions", ""),
                                          options.get("sender_account_id"), require_ai=True)
        except Exception as exc:  # noqa: BLE001 - the research stays valid; the email can be written later
            logger.warning("Writing the email for %s failed: %s", url, exc)
            note = f"The email was not written: {str(exc)[:300]}"
    return {"url": url, "status": status, "lead": lead, "analysis": result["research"], "intelligence": result,
            "open_draft": _open_draft(lead["id"]), "note": note}


def resume_interrupted_studies():
    """Continue studies that a restart cut short (called once when the backend starts)."""
    from api import jobs
    ids = odb.interrupted_website_batches()
    if not ids:
        return None

    def run(progress, _log):
        for batch_id in ids:
            run_study(batch_id, progress=progress)
        return {"batch_ids": ids}

    try:
        logger.info("Resuming %s interrupted website study batch(es)", len(ids))
        return jobs.start_job("website_batch", {"batch_id": ids[-1], "resumed": True}, run, group="website_study")
    except jobs.JobBusy:
        return None  # still running in this process


def study_view(batch_id):
    """A batch as shown on the page: one compact row per website."""
    batch = odb.get_website_batch(batch_id)
    if not batch:
        raise LookupError("Website batch not found.")
    leads = {lead["id"]: lead for lead in get_by_ids([i["lead_id"] for i in batch["items"] if i["lead_id"]])}
    jobs_by_draft, names = {}, {}
    for item in batch["items"]:
        lead = leads.get(item["lead_id"])
        if not lead:
            continue
        item.update(business_name=lead.get("business_name") or "", industry=lead.get("industry") or "", email=lead.get("email") or "")
        try:
            a = _analysis(lead)
        except OutreachError:
            continue
        assessment = a.get("prospect_assessment") or {}
        item.update(
            suitability=_effective_suitability(a) or "", score=assessment.get("suitability_score"),
            rationale=assessment.get("rationale", ""), pages_read=len((a.get("site") or {}).get("pages") or []),
            opportunities=[o["opportunity"] for o in assessment.get("opportunity_assessments") or [] if o.get("decision") == "pursue"][:3],
        )
        draft = odb.get_draft(item["draft_id"]) if item["draft_id"] else odb.active_draft_for_lead(lead["id"])
        item.update(draft_id=draft["id"] if draft else None, draft_status=draft["status"] if draft else "",
                    draft_subject=draft["subject"] if draft else "")
        if draft:
            jobs_by_draft[draft["id"]] = item
            if draft.get("campaign_id") not in (None, "", *odb.STANDING_IDS):
                item["campaign"] = names.setdefault(draft["campaign_id"], (odb.get_campaign(draft["campaign_id"]) or {}).get("name") or "a campaign")
    for job in odb.queue_state(list(jobs_by_draft)):
        jobs_by_draft[job["draft_id"]].update(queue_status=job["status"], queue_error=job["error"] or "")
    return batch


def _save_analysis(site, result, business_info=None, user_notes="", existing_lead=None):
    email, email_status = _best_email(site)  # may ask DNS, so outside the lock
    with _save_lock:
        lead = _store_analysis(site, result, email, email_status, user_notes, existing_lead)
        if site.get("pages"):
            odb.save_website_pages(lead["id"], site["pages"])
    return lead


def _store_analysis(site, result, email, email_status, user_notes, existing_lead):
    lead = existing_lead or find_lead_by_website(site.get("final_url")) or find_lead_by_website(site.get("url"))
    previous = lead.get("ai_analysis") if lead else None
    if isinstance(previous, str):
        try:
            previous = json.loads(previous or "{}")
        except ValueError:
            previous = {}
    historical = list(previous.get("historical_analyses") or []) if isinstance(previous, dict) else []
    if isinstance(previous, dict) and previous:
        current = {key: value for key, value in previous.items() if key != "historical_analyses"}
        historical.append(current)
    old_override = None
    if isinstance(previous, dict):
        old_override = previous.get("manual_override")
        if not old_override and previous.get("workflow") == "website":
            old_override = previous.get("override")
    wrapper = {
        "workflow": "business_research_intelligence",
        "version": 1,
        "analyzed_at": now_iso(),
        "site": _site_metadata(site),
        "research": result.get("research") or {},
        "opportunities": result.get("opportunities"),
        "prospect_assessment": result.get("prospect_assessment"),
        "stages": result.get("stages") or {},
        "status": result.get("status", "incomplete"),
        "error": result.get("error", ""),
        "manual_override": old_override,
        "user_notes": str(user_notes or "").strip()[:2000],
        "historical_analyses": historical,
    }
    assessment = wrapper.get("prospect_assessment") or {}
    suitability = assessment.get("prospect_suitability") if wrapper["status"] == "complete" else None
    overridden_suitability = {"relevant": "suitable", "not_relevant": "not_suitable"}.get((old_override or {}).get("decision"))
    lead_status = None
    if wrapper["status"] == "complete":
        lead_status = LEAD_STATUS.get(overridden_suitability or suitability, "REVIEW")
    elif overridden_suitability:
        # A human override is an explicit decision; otherwise incomplete new
        # research must not erase an existing lead classification.
        lead_status = LEAD_STATUS[overridden_suitability]
    elif lead is None:
        lead_status = "REVIEW"
    fields = {"ai_analysis": wrapper}
    if wrapper["status"] == "complete" and suitability:
        fields["fit_reason"] = str(assessment.get("rationale") or "")[:500]

    if lead is None:
        info = wrapper["research"].get("business_identity", {})
        business = wrapper["research"].get("business_understanding", {})
        new_id = insert_lead({
            **fields,
            "business_name": info.get("business_name") or site_key(site.get("final_url") or site.get("url")),
            "website": site.get("final_url") or site.get("url"),
            "industry": info.get("industry", ""),
            "services": ", ".join(business.get("main_services", []))[:1000],
            "email": email,
            "email_status": email_status,
            "phone": (site.get("phones") or [""])[0],
            "source": "Website Outreach",
            "lead_status": lead_status or "REVIEW",
            "lead_score": 0,
            "email_sent": 0,
        })
        return _lead(new_id)

    if int(lead.get("email_sent") or 0) != 1 and lead_status:
        fields["lead_status"] = lead_status
    # Fill empty enrichment fields only; do not overwrite user-entered values.
    info = wrapper["research"].get("business_identity", {})
    business = wrapper["research"].get("business_understanding", {})
    for key, value in (("business_name", info.get("business_name")), ("industry", info.get("industry")),
                       ("services", ", ".join(business.get("main_services", []))[:1000]),
                       ("phone", (site.get("phones") or [""])[0])):
        if value and not str(lead.get(key) or "").strip():
            fields[key] = value
    if email and not str(lead.get("email") or "").strip():
        fields.update(email=email, email_status=email_status)
    update_lead_fields(lead["id"], fields)
    return _lead(lead["id"])


def get_website_lead(lead_id):
    lead = _lead(lead_id)
    return _public_result(lead, _analysis(lead))


def override_decision(lead_id, decision, note=""):
    """
    Record a team member's decision next to the AI's. decision=None removes
    the override and the AI's decision applies again.
    """
    lead = _lead(lead_id)
    a = _analysis(lead)
    if decision in (None, ""):
        a["manual_override"] = None
    else:
        if decision not in ("relevant", "not_relevant"):
            raise OutreachError("Override must be 'relevant' or 'not_relevant'.")
        note = str(note or "").strip()
        if len(note) < 3:
            raise OutreachError("Add a short reason for the override (for example what you know about the company).")
        a["manual_override"] = {"decision": decision, "note": note[:500], "at": now_iso(), "by": "team member"}
    fields = {"ai_analysis": a}
    if int(lead.get("email_sent") or 0) != 1 and _stages_complete(a):
        mapped = {"relevant": "suitable", "not_relevant": "not_suitable"}.get(decision)
        fields["lead_status"] = LEAD_STATUS.get(mapped or _effective_suitability(a), "REVIEW")
    update_lead_fields(lead["id"], fields)
    return get_website_lead(lead["id"])


def _snapshot(a):
    """Keep research, opportunity analysis, and decision evidence with each draft."""
    return {key: a.get(key) for key in ("research", "opportunities", "prospect_assessment", "manual_override", "analyzed_at")}


def _stages_complete(a):
    if not isinstance(a, dict) or a.get("workflow") != "business_research_intelligence" or a.get("status") != "complete":
        return False
    stages = a.get("stages") or {}
    required = ("prompt1_research", "prompt2_website_digital", "prompt2_automation", "prompt3_prospect_assessment")
    return all((stages.get(name) or {}).get("status") == "succeeded" for name in required)


def _effective_suitability(a):
    manual = (a.get("manual_override") or {}).get("decision")
    if manual in {"relevant", "not_relevant"}:
        return {"relevant": "suitable", "not_relevant": "not_suitable"}[manual]
    return (a.get("prospect_assessment") or {}).get("prospect_suitability")


def _recommended_service_id(a):
    selected = (a.get("prospect_assessment") or {}).get("selected_services") or []
    if not selected or not selected[0].get("service_id"):
        return ""
    sid = str(selected[0]["service_id"])
    return sid if service_knowledge.get(sid) else ""


def create_website_draft(lead_id, recipient_email, service_id=None, tone="", instructions="",
                         sender_account_id=None, ai_factory=None, require_ai=False):
    lead = _lead(lead_id)
    a = _analysis(lead)
    if not _stages_complete(a):
        detail = a.get("error") or "One or more research stages are incomplete."
        raise OutreachError(f"Email generation is blocked until Prompt 1, both Prompt 2 assessments, and Prompt 3 complete. {detail}")
    effective = _effective_suitability(a)
    if effective != "suitable":
        raise OutreachError("Prompt 3 did not mark this business suitable. Review the evidence or save a manual suitability decision before drafting.")
    email = _check_email(recipient_email)
    sid, category = _check_service(service_id or _recommended_service_id(a))
    tone = _check_tone(tone)
    account_id = _account(sender_account_id)

    existing = odb.active_draft_for_lead(lead["id"])
    if existing:
        return {"draft": outreach.get_draft(existing["id"]), "existing": True}

    if not str(lead.get("email") or "").strip():
        update_lead_fields(lead["id"], {"email": email, "email_status": validate(email)})
        lead = _lead(lead["id"])

    instructions = str(instructions or "").strip()[:1000]
    history = odb.contact_history([email]).get(email)
    ctx = {
        "kind": "website",
        "website": _snapshot(a),
        "tone": tone,
        "instructions": instructions,
        "prospect_suitability": effective,
        "fit_reason": (a.get("prospect_assessment") or {}).get("rationale", ""),
        "proposal_category": category,
        "industry": (a.get("research") or {}).get("business_identity", {}).get("industry", ""),
        "contact_history": history,
    }
    rtype, evidence = suggest_from_evidence(email, lead.get("job_title"))
    ctx.update(recipient_type_source="rule" if rtype else "default", recipient_type_evidence=evidence)
    subject, body, source, ai_error = outreach.build_content(
        lead, rtype or "general", sid, account_id, outreach._ai_client(ai_factory), None, instructions,
        kind="website", ctx=ctx, tone=tone, recipient_email=email)
    if require_ai and source != "ai":
        raise OutreachError(ai_error or "The AI is not available, so no personalised email could be written.")
    draft = outreach.new_draft({
        "lead_id": lead["id"],
        "recipient_email": email,
        "recipient_name": outreach.recipient_name(lead),
        "business_name": a.get("company_name") or lead.get("business_name", ""),
        "website": lead.get("website") or "",
        "recipient_type": rtype or "general",
        "proposal_id": sid,
        "proposal_category": category,
        "sender_account_id": account_id,
        "campaign_id": odb.standing_campaign("website")["id"],
        "generated_subject": subject,
        "generated_body": body,
        "subject": subject,
        "body": body,
        "source": source,
        "error": ai_error,
        "context": ctx,
    })
    return {"draft": outreach.get_draft(draft["id"]), "existing": False}


def create_verified_website_draft(lead_id, tone="", instructions="", sender_account_id=None, ai_factory=None, service_id=None, require_ai=False):
    """Bulk helper: use only a website-found address validated as VALID."""
    lead = _lead(lead_id)
    a = _analysis(lead)
    if not _stages_complete(a):
        raise OutreachError("Website research and all opportunity/suitability stages must complete before email drafting.")
    if _effective_suitability(a) != "suitable":
        raise OutreachError("Prompt 3 has not marked this business suitable for outreach.")
    raw_email = str(lead.get("email") or "").strip().lower()
    if not raw_email or str(lead.get("email_status") or "").upper() not in ("VALID", "VERIFIED"):
        raise OutreachError("No verified website email address is available.")
    email = _check_email(raw_email)
    return create_website_draft(lead_id, email, service_id or _recommended_service_id(a), tone,
                                instructions, sender_account_id, ai_factory, require_ai)


def create_verified_website_drafts_batch(lead_ids, tone="", instructions="", sender_account_id=None, service_id=None):
    """Create one standard reviewable draft per eligible lead; isolate errors per row."""
    if len(lead_ids) > 50:
        raise OutreachError("At most 50 websites can be drafted in one batch.")
    tone = _check_tone(tone)
    results, seen = [], set()
    for lead_id in lead_ids:
        try:
            lid = int(lead_id)
            if lid in seen:
                results.append({"lead_id": lid, "status": "skipped", "reason": "Duplicate lead selection."})
                continue
            seen.add(lid)
            lead = _lead(lid)
            batch_analysis = _analysis(lead)
            batch_email = str(lead.get("email") or "").strip().lower()
            email_error = ""
            if not batch_email or str(lead.get("email_status") or "").upper() not in ("VALID", "VERIFIED"):
                email_error = "No verified website email address is available."
            else:
                try:
                    _check_email(batch_email)
                except OutreachError as exc:
                    email_error = str(exc)
            if not _stages_complete(batch_analysis):
                results.append({"lead_id": lid, "status": "skipped", "reason": "Research and all opportunity/suitability stages must complete before email drafting."})
                continue
            if _effective_suitability(batch_analysis) != "suitable":
                results.append({"lead_id": lid, "status": "skipped", "reason": "Prompt 3 has not marked this business suitable for outreach."})
                continue
            if email_error:
                results.append({"lead_id": lid, "status": "skipped", "reason": email_error})
                continue
            existing = odb.active_draft_for_lead(lid)
            if existing:
                if existing.get("source") in ("ai", "template") and (existing.get("context") or {}).get("kind") == "website":
                    results.append({"lead_id": lid, "status": "existing", "draft": outreach.get_draft(existing["id"])})
                else:
                    results.append({"lead_id": lid, "status": "skipped", "reason": "This lead already has an active draft from another workflow."})
                continue
            result = create_verified_website_draft(lid, tone, instructions, sender_account_id, service_id=service_id)
            results.append({"lead_id": lid, "status": "existing" if result["existing"] else "created",
                            "draft": result["draft"]})
        except Exception as exc:  # continue to other selected websites
            results.append({"lead_id": lead_id, "status": "skipped", "reason": str(exc)[:400]})
    return {"results": results,
            "created": sum(r["status"] == "created" for r in results),
            "existing": sum(r["status"] == "existing" for r in results),
            "skipped": sum(r["status"] == "skipped" for r in results)}


def recent_website(limit=50):
    out = []
    for lead in get_website_analyzed(limit):
        try:
            a = _analysis(lead)
        except OutreachError:
            continue
        out.append({
            "lead_id": lead["id"],
            "business_name": lead.get("business_name", ""),
            "website": lead.get("website", ""),
            "email": lead.get("email", ""),
            "decision": (a.get("prospect_assessment") or {}).get("prospect_suitability", "needs_review"),
            "effective_decision": _effective_suitability(a) or "needs_review",
            "overridden": bool(a.get("manual_override")),
            "recommended_service": _recommended_service_id(a),
            "stage_status": a.get("status", "incomplete"),
            "analyzed_at": a.get("analyzed_at"),
            "email_sent": int(lead.get("email_sent") or 0),
            "open_draft": _open_draft(lead["id"]),
        })
    return out


# ============================================================
# MANUAL EMAIL GENERATOR
# ============================================================

def create_manual_draft(data, ai_factory=None):
    """
    data: email (required), name, company, industry, notes, service_id,
    purpose, tone, instructions, sender_account_id.
    """
    email = _check_email(data.get("email"))
    sid, category = _check_service(data.get("service_id"))
    tone = _check_tone(data.get("tone"))
    purpose = data.get("purpose") or "introduction"
    if purpose not in MANUAL_PURPOSES:
        raise OutreachError(f"Purpose must be one of: {', '.join(MANUAL_PURPOSES)}.")
    account_id = _account(data.get("sender_account_id"))
    known = {k: str(data.get(k) or "").strip()[:limit] for k, limit in
             (("name", 100), ("company", 120), ("industry", 120), ("notes", 1000))}

    lead = find_lead_by_email(email)
    if lead is None:
        lead = _lead(insert_lead({
            "business_name": known["company"],
            "contact_name": known["name"],
            "industry": known["industry"],
            "email": email,
            "email_status": "VALID",
            "source": "Manual email",
            "lead_status": "NEW",  # never "qualified": nothing was assessed
            "lead_score": 0,
            "email_sent": 0,
        }))
    else:
        fill = {k: v for k, v in (("contact_name", known["name"]), ("business_name", known["company"]),
                                   ("industry", known["industry"])) if v and not str(lead.get(k) or "").strip()}
        if fill:
            update_lead_fields(lead["id"], fill)
            lead = _lead(lead["id"])

    existing = odb.active_draft_for_lead(lead["id"])
    if existing:
        return {"draft": outreach.get_draft(existing["id"]), "existing": True}

    instructions = str(data.get("instructions") or "").strip()[:1000]
    history = odb.contact_history([email]).get(email)
    ctx = {
        "kind": "manual",
        "manual": {**known, "purpose": purpose},
        "tone": tone,
        "instructions": instructions,
        "proposal_category": category,
        "contact_history": history,
        "contact_name": known["name"],
    }
    rtype, evidence = suggest_from_evidence(email)
    ctx.update(recipient_type_source="rule" if rtype else "default", recipient_type_evidence=evidence)
    greet = {"contact_name": known["name"], "business_name": known["company"]}
    subject, body, source, ai_error = outreach.build_content(
        greet, rtype or "general", sid, account_id, outreach._ai_client(ai_factory), None, instructions,
        kind="manual", ctx=ctx, tone=tone, recipient_email=email)
    draft = outreach.new_draft({
        "lead_id": lead["id"],
        "recipient_email": email,
        "recipient_name": outreach.recipient_name(greet),
        "business_name": known["company"],
        "website": "",
        "recipient_type": rtype or "general",
        "proposal_id": sid,
        "proposal_category": category,
        "sender_account_id": account_id,
        "campaign_id": odb.standing_campaign("manual")["id"],
        "generated_subject": subject,
        "generated_body": body,
        "subject": subject,
        "body": body,
        "source": source,
        "error": ai_error,
        "context": ctx,
    })
    return {"draft": outreach.get_draft(draft["id"]), "existing": False}


def recent_manual(limit=50):
    return outreach.list_drafts(campaign_id=odb.STANDING_CAMPAIGNS["manual"][0])[:limit]
