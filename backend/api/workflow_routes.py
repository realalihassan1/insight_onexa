"""
API for the two manual email workflows (see outreach_workflows.py):

    Website-Based Smart Outreach   /api/website-outreach/...
    Manual Email Generator         /api/manual-email/...

Generated emails are ordinary drafts: edit, regenerate, preview and send
them with the /api/drafts endpoints.
"""

from typing import Literal, Optional
import uuid

from fastapi import APIRouter, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

import outreach_workflows as wf
from ai import service_knowledge
from ai.email_generator import MANUAL_PURPOSES, TONES
from api import jobs
from api.outreach_routes import _call
from database import outreach_db as odb
from discovery import web_discovery

router = APIRouter()


@router.get("/api/email-options")
def email_options():
    """Services, tones and purposes for the dropdowns."""
    return {
        "services": service_knowledge.public_list(),
        "tones": [{"key": k, "label": k.capitalize(), "description": v} for k, v in TONES.items()],
        "purposes": [{"key": k, "description": v} for k, v in MANUAL_PURPOSES.items()],
    }


# ------------------------------------------------------------
# Website-Based Smart Outreach
# ------------------------------------------------------------

class AnalyzeIn(BaseModel):
    url: str = Field(..., max_length=500)
    notes: str = Field("", max_length=2000)


class AnalyzeManyIn(BaseModel):
    urls: list[str] = Field(..., min_length=1, max_length=100)
    source: str = "manual"
    source_lead_ids: list[Optional[int]] = Field(default_factory=list, max_length=100)
    original_sources: list[str] = Field(default_factory=list, max_length=100)
    source_campaign_ids: list[str] = Field(default_factory=list, max_length=100)
    source_statuses: list[str] = Field(default_factory=list, max_length=100)
    # Study Businesses: also write a personalised email for every good fit.
    write_emails: bool = False
    tone: str = ""
    instructions: str = Field("", max_length=1000)
    sender_account_id: Optional[int] = None


class DiscoverIn(BaseModel):
    keyword: str = Field(..., min_length=2, max_length=120)
    location: str = Field("", max_length=160)
    limit: int = Field(20, ge=1, le=100)
    provider: Literal["auto", "google_places", "serper"] = "auto"
    country: str = Field("", pattern=r"^([A-Za-z]{2})?$")


class WebsiteCampaignIn(BaseModel):
    name: str = Field(..., min_length=1, max_length=120)
    draft_ids: list[int] = Field(..., min_length=1, max_length=500)


class OverrideIn(BaseModel):
    decision: Optional[Literal["relevant", "not_relevant"]] = None  # None = remove the override
    note: str = Field("", max_length=500)


class WebsiteDraftIn(BaseModel):
    recipient_email: str = Field(..., max_length=254)
    service_id: Optional[str] = None
    tone: str = ""
    instructions: str = Field("", max_length=1000)
    sender_account_id: Optional[int] = None


class BulkWebsiteDraftIn(BaseModel):
    lead_ids: list[int] = Field(..., min_length=1, max_length=50)
    service_id: Optional[str] = None
    tone: str = ""
    instructions: str = Field("", max_length=1000)
    sender_account_id: Optional[int] = None


@router.post("/api/website-outreach/analyze")
def website_analyze(req: AnalyzeIn):
    return _call(wf.analyze_website, req.url, req.notes)


@router.post("/api/website-outreach/analyze-batch")
def website_analyze_batch(req: AnalyzeManyIn):
    _call(wf._check_tone, req.tone)
    if req.sender_account_id:
        _call(wf._account, req.sender_account_id)
    options = req.model_dump(include={"write_emails", "tone", "instructions", "sender_account_id"})
    batch_id = uuid.uuid4().hex[:16]

    def run(progress, _log):
        return wf.process_website_batch(
            req.urls, source=req.source, source_lead_ids=req.source_lead_ids, original_sources=req.original_sources,
            source_campaign_ids=req.source_campaign_ids, source_statuses=req.source_statuses, progress=progress,
            batch_id=batch_id, options=options)

    try:
        return jobs.start_job("website_batch", {"batch_id": batch_id, **req.model_dump()}, run, group="website_study")
    except jobs.JobBusy as exc:
        return _study_busy(exc)


def _study_busy(exc):
    return JSONResponse(status_code=409, content={
        "detail": "Another study is still running. Wait for it to finish, or stop it first.", "active_job": exc.job})


@router.post("/api/website-outreach/batches/{batch_id}/cancel")
def website_batch_cancel(batch_id: str):
    if not odb.website_batch_status(batch_id):
        raise HTTPException(404, "Website batch not found.")
    odb.cancel_website_batch(batch_id)
    return wf.study_view(batch_id)


@router.post("/api/website-outreach/batches/{batch_id}/retry")
def website_batch_retry(batch_id: str):
    """Study the failed or stopped websites of a batch again."""
    batch = _call(wf.study_view, batch_id)
    if not any(i["status"] in ("FAILED", "CANCELLED") for i in batch["items"]) and batch["status"] != "RUNNING":
        raise HTTPException(400, "This batch has no failed or stopped websites.")

    def run(progress, _log):
        odb.reopen_website_batch(batch_id)
        return wf.run_study(batch_id, progress=progress)

    try:
        return jobs.start_job("website_batch", {"batch_id": batch_id, "retry": True}, run, group="website_study")
    except jobs.JobBusy as exc:
        return _study_busy(exc)


@router.post("/api/website-outreach/campaign")
def website_campaign(req: WebsiteCampaignIn):
    """Collect reviewed website emails in a named campaign. Nothing is queued or sent."""
    return _call(odb.create_campaign_from_drafts, req.name, req.draft_ids)


@router.get("/api/website-discovery/providers")
def discovery_providers():
    return {"providers": web_discovery.providers()}


@router.post("/api/website-discovery/search")
def discovery_search(req: DiscoverIn):
    if not any(p["configured"] and req.provider in ("auto", p["key"]) for p in web_discovery.providers()):
        needed = " or ".join(p["setting"] for p in web_discovery.providers() if req.provider in ("auto", p["key"]))
        raise HTTPException(400, f"Website discovery is not configured. Add {needed} to the backend .env file and restart the backend.")
    try:
        return jobs.start_job("website_discovery", req.model_dump(), lambda progress, _log: web_discovery.search(
            req.keyword, req.location, req.limit, req.provider, req.country, progress), group="website_discovery")
    except jobs.JobBusy as exc:
        return JSONResponse(status_code=409, content={"detail": "A website search is already running.", "active_job": exc.job})


@router.get("/api/website-outreach/batches")
def website_batches():
    items = odb.list_website_batches()
    return {"items": items}


@router.get("/api/website-outreach/batches/{batch_id}")
def website_batch(batch_id: str):
    return _call(wf.study_view, batch_id)


@router.post("/api/website-outreach/drafts-batch")
def website_drafts_batch(req: BulkWebsiteDraftIn):
    return _call(wf.create_verified_website_drafts_batch,
                 req.lead_ids, req.tone, req.instructions, req.sender_account_id, req.service_id)


@router.get("/api/website-outreach/recent")
def website_recent():
    return {"items": wf.recent_website()}


# ------------------------------------------------------------
# Manual Email Generator
# ------------------------------------------------------------

class ManualDraftIn(BaseModel):
    email: str = Field(..., max_length=254)
    name: str = Field("", max_length=100)
    company: str = Field("", max_length=120)
    industry: str = Field("", max_length=120)
    notes: str = Field("", max_length=1000)
    service_id: Optional[str] = None
    purpose: str = "introduction"
    tone: str = ""
    instructions: str = Field("", max_length=1000)
    sender_account_id: Optional[int] = None


@router.post("/api/manual-email/draft")
def manual_draft(req: ManualDraftIn):
    return _call(wf.create_manual_draft, req.model_dump())


@router.get("/api/manual-email/recent")
def manual_recent():
    return {"drafts": wf.recent_manual()}


# Keep static/special website routes before the lead_id catch-all.
@router.get("/api/website-outreach/{lead_id}")
def website_get(lead_id: int):
    return _call(wf.get_website_lead, lead_id)


@router.get("/api/website-outreach/{lead_id}/pages")
def website_pages(lead_id: int):
    """The page texts the latest study of this company was based on."""
    return {"pages": odb.website_pages(lead_id)}


@router.post("/api/website-outreach/{lead_id}/override")
def website_override(lead_id: int, req: OverrideIn):
    return _call(wf.override_decision, lead_id, req.decision, req.note)


@router.post("/api/website-outreach/{lead_id}/draft")
def website_draft(lead_id: int, req: WebsiteDraftIn):
    return _call(wf.create_website_draft, lead_id, req.recipient_email, req.service_id, req.tone,
                 req.instructions, req.sender_account_id)
