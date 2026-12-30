"use client";

import Link from "next/link";
import { useCallback, useEffect, useRef, useState } from "react";
import { DataTable } from "@/components/DataTable";
import { accountLabel, DecisionBadge, DraftEditor, SendConfirmModal, SendResultCard, StatusBadge, TONES, useDraftSender } from "@/components/drafts";
import { Alert, Badge, Button, Card, Field, inputCls, Modal, PageHeader, ProgressBar } from "@/components/ui";
import { WebsiteDiscovery } from "@/components/WebsiteDiscovery";
import { useEmailRefs } from "@/components/workspace";
import { useAppState } from "@/lib/app-state";
import { api, ApiError } from "@/lib/api";
import { formatDate, websiteHref } from "@/lib/format";
import type { Draft, StudyItem, WebsiteBatch, WebsiteBatchSummary, WebsiteRecent, WebsiteResult } from "@/lib/types";

const errMsg = (e: unknown) => (e instanceof ApiError ? e.message : String(e));

const DECISION_TEXT: Record<string, { tone: "success" | "error" | "warning"; title: string }> = {
  suitable: { tone: "success", title: "Suitable prospect" },
  not_suitable: { tone: "error", title: "Not suitable" },
  needs_review: { tone: "warning", title: "Needs human review" },
};

const BATCH_KEY = "onexa.websiteOutreachBatch";
const MAX_URLS = 100;
const OPEN = ["PENDING", "READING", "STUDYING"];
const IN_QUEUE = ["PENDING", "RETRYING", "PROCESSING"];

const STATUS: Record<string, { label: string; color: string }> = {
  PENDING: { label: "Waiting", color: "queued" },
  READING: { label: "Reading website", color: "running" },
  STUDYING: { label: "Studying business", color: "running" },
  QUALIFIED: { label: "Good fit", color: "QUALIFIED" },
  NO_EMAIL: { label: "Good fit, no email", color: "REVIEW" },
  REVIEW: { label: "Needs review", color: "REVIEW" },
  REJECTED: { label: "Not a fit", color: "CANCELLED" },
  DUPLICATE: { label: "Duplicate", color: "CANCELLED" },
  FAILED: { label: "Could not study", color: "FAILED" },
  CANCELLED: { label: "Stopped", color: "CANCELLED" },
};
const QUEUE_LABEL: Record<string, string> = {
  PENDING: "In queue", RETRYING: "Will retry", PROCESSING: "Sending", ACCEPTED: "Sent", DRY_RUN: "Dry run done", FAILED: "Sending failed", CANCELLED: "Removed from queue",
};
const FILTERS: Array<{ key: string; label: string; match: (i: StudyItem) => boolean }> = [
  { key: "all", label: "All", match: () => true },
  { key: "fit", label: "Good fit", match: (i) => i.status === "QUALIFIED" || i.status === "NO_EMAIL" },
  { key: "review", label: "Needs review", match: (i) => i.status === "REVIEW" },
  { key: "email", label: "Emails to review", match: (i) => i.draft_status === "AWAITING_REVIEW" || i.draft_status === "DRAFT" },
  { key: "approved", label: "Approved", match: (i) => i.draft_status === "APPROVED" },
  { key: "sent", label: "Sent", match: (i) => i.draft_status === "SENT" },
  { key: "rejected", label: "Not a fit", match: (i) => i.status === "REJECTED" },
  { key: "failed", label: "Problems", match: (i) => ["FAILED", "CANCELLED", "DUPLICATE"].includes(i.status) || i.queue_status === "FAILED" },
];

/** One address per website; text that isn't an address is kept so the study can report it. */
function cleanUrls(text: string) {
  const urls: string[] = [];
  const invalid: string[] = [];
  const seen = new Set<string>();
  for (const item of text.split(/[\r\n,;]+/).map((x) => x.trim()).filter(Boolean)) {
    let key = item.toLowerCase();
    try {
      const parsed = new URL(/^https?:\/\//i.test(item) ? item : `https://${item}`);
      if (!parsed.hostname.includes(".")) throw new Error();
      key = parsed.host.replace(/^www\./, "").toLowerCase();
    } catch {
      invalid.push(item);
    }
    if (!seen.has(key)) { seen.add(key); urls.push(item); }
  }
  return { urls, invalid };
}

const siteName = (value: string) => {
  try { return new URL(/^https?:\/\//i.test(value) ? value : `https://${value}`).hostname.replace(/^www\./, "").toLowerCase(); } catch { return ""; }
};

export default function WebsiteOutreachView() {
  const { dataVersion } = useAppState();
  const refs = useEmailRefs();
  const directoryImport = useRef(false);
  const detailRef = useRef<HTMLDivElement>(null);
  const resultsRef = useRef<HTMLDivElement>(null);

  const [url, setUrl] = useState("");
  const [notes, setNotes] = useState("");
  const [analyzing, setAnalyzing] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [message, setMessage] = useState<React.ReactNode>(null);
  const [result, setResult] = useState<WebsiteResult | null>(null);

  // The study lives in the database; the page only shows its saved state.
  const [bulkUrls, setBulkUrls] = useState("");
  const [batchId, setBatchId] = useState<string>();
  const [batch, setBatch] = useState<WebsiteBatch | null>(null);
  const [batches, setBatches] = useState<WebsiteBatchSummary[]>([]);
  const [filter, setFilter] = useState("all");
  const [busy, setBusy] = useState("");
  const [drafts, setDrafts] = useState<Draft[]>([]);
  const [confirmIds, setConfirmIds] = useState<number[] | null>(null);
  const [campaignName, setCampaignName] = useState<string | null>(null);

  const [recent, setRecent] = useState<WebsiteRecent[]>([]);
  const [recentLoading, setRecentLoading] = useState(true);

  // Email form
  const [recipient, setRecipient] = useState("");
  const [serviceId, setServiceId] = useState("");
  const [tone, setTone] = useState("");
  const [instructions, setInstructions] = useState("");
  const [account, setAccount] = useState<number | "">("");
  const [writing, setWriting] = useState(false);
  const [writeMsg, setWriteMsg] = useState<string | null>(null);

  // Override
  const [ovDecision, setOvDecision] = useState<"relevant" | "not_relevant">("relevant");
  const [ovNote, setOvNote] = useState("");
  const [ovBusy, setOvBusy] = useState(false);

  const [editorId, setEditorId] = useState<number | null>(null);

  const loadRecent = useCallback(async () => {
    setRecentLoading(true);
    try {
      setRecent((await api.websiteRecent()).items);
    } catch {
      /* the list is optional */
    } finally {
      setRecentLoading(false);
    }
  }, []);

  const loadBatches = useCallback(async () => {
    try { setBatches((await api.websiteBatches()).items); } catch { /* retain the current view */ }
  }, []);

  const selectBatch = useCallback((id: string | undefined) => {
    setBatchId(id);
    try {
      if (id) window.localStorage.setItem(BATCH_KEY, id);
      else window.localStorage.removeItem(BATCH_KEY);
    } catch { /* not remembered */ }
  }, []);

  const loadBatch = useCallback(async (id: string) => {
    const loaded = await api.websiteBatch(id);
    setBatch(loaded);
    return loaded;
  }, []);

  // Follow a running study, or emails that are on their way through the queue.
  useEffect(() => {
    if (!batchId) { setBatch(null); return; }
    let stop = false;
    let misses = 0;
    let timer: ReturnType<typeof setTimeout> | undefined;
    const tick = async () => {
      let next = 0;
      try {
        const loaded = await api.websiteBatch(batchId);
        if (stop) return;
        misses = 0;
        setBatch(loaded);
        // After Stop, websites already being studied still finish.
        if (loaded.status === "RUNNING" || loaded.items.some((i) => OPEN.includes(i.status))) next = 1500;
        else if (loaded.items.some((i) => IN_QUEUE.includes(i.queue_status || ""))) next = 5000;
      } catch (e) {
        if (stop) return;
        misses += 1;
        if (e instanceof ApiError && e.status === 404 && misses > 3) { selectBatch(undefined); return; }
        next = Math.min(10000, 1000 * misses);
      }
      if (next) timer = setTimeout(tick, next);
    };
    void tick();
    return () => { stop = true; if (timer) clearTimeout(timer); };
  }, [batchId, batch?.status, batch?.items.some((i) => IN_QUEUE.includes(i.queue_status || "")), selectBatch]);

  useEffect(() => {
    if (!batch || batch.status === "RUNNING") return;
    void loadRecent();
    void loadBatches();
  }, [batch?.id, batch?.status, loadRecent, loadBatches]);

  useEffect(() => {
    const params = new URLSearchParams(window.location.search);
    const extracted = params.get("extractUrls");
    directoryImport.current = params.get("source") === "directory";
    if (extracted) {
      setBulkUrls(extracted);
      window.history.replaceState({}, "", window.location.pathname);
    }
    try { setBatchId(window.localStorage.getItem(BATCH_KEY) || undefined); } catch { /* start empty */ }
  }, []);

  useEffect(() => {
    void loadRecent();
    void loadBatches();
  }, [loadRecent, loadBatches, dataVersion]);

  const sender = useDraftSender(() => {
    void loadRecent();
    if (batchId) loadBatch(batchId).catch(() => undefined);
  });

  const show = (r: WebsiteResult) => {
    setResult(r);
    setError(null);
    setWriteMsg(null);
    setUrl(r.site.url);
    setRecipient(r.lead.email || r.site.contacts.emails[0] || "");
    setServiceId(r.intelligence.prospect_assessment?.selected_services?.[0]?.service_id || "");
    setOvDecision(r.intelligence.prospect_assessment?.prospect_suitability === "suitable" ? "not_relevant" : "relevant");
    setOvNote("");
  };

  const openResearch = async (leadId: number) => {
    try {
      show(await api.websiteLead(leadId));
      requestAnimationFrame(() => detailRef.current?.scrollIntoView({ behavior: "smooth", block: "start" }));
    } catch (e) { setError(errMsg(e)); }
  };

  const analyze = async (withNotes: boolean) => {
    setAnalyzing(true);
    setError(null);
    try {
      show(await api.analyzeWebsite(url, withNotes ? notes : ""));
      void loadRecent();
      if (batchId) await loadBatch(batchId);
    } catch (e) {
      setError(errMsg(e));
    } finally {
      setAnalyzing(false);
    }
  };

  const act = async (name: string, fn: () => Promise<void>) => {
    setBusy(name); setError(null); setMessage(null);
    try { await fn(); } catch (e) { setError(errMsg(e)); } finally { setBusy(""); }
  };

  const study = () => act("study", async () => {
    const { urls } = cleanUrls(bulkUrls);
    if (!urls.length) throw new Error("Paste at least one website address, one per line.");
    if (urls.length > MAX_URLS) throw new Error(`Study at most ${MAX_URLS} websites at a time (you have ${urls.length}).`);
    let origins: string[] = [];
    let states: string[] = [];
    if (directoryImport.current) {
      const history = await api.extractorHistory().then((r) => r.items).catch(() => []);
      const matches = urls.map((u) => history.find((row) => siteName(row.company_url) === siteName(u)));
      origins = matches.map((m, i) => m?.company_url || urls[i]);
      states = matches.map((m) => m?.outreach_status || "");
    }
    const job = await api.studyWebsites({
      urls, source: directoryImport.current ? "directory-leads" : "manual", original_sources: origins, source_statuses: states,
      write_emails: true, tone, instructions, sender_account_id: account === "" ? null : account,
    });
    setFilter("all");
    setBatch(null);
    selectBatch(job.params?.batch_id);
    setTimeout(() => resultsRef.current?.scrollIntoView({ behavior: "smooth", block: "start" }), 600);
  });

  const items = batch?.items || [];
  const running = batch?.status === "RUNNING";
  const count = (...statuses: string[]) => items.filter((i) => statuses.includes(i.status)).length;
  const approved = items.filter((i) => i.draft_status === "APPROVED" && i.draft_id && !i.campaign && !IN_QUEUE.includes(i.queue_status || ""));
  const toReview = items.filter((i) => i.draft_status === "AWAITING_REVIEW" || i.draft_status === "DRAFT");
  const unwritten = items.filter((i) => i.suitability === "suitable" && i.lead_id && i.email && !i.draft_id && !OPEN.includes(i.status) && i.status !== "DUPLICATE");
  const retryable = count("FAILED", "CANCELLED");
  const visible = items.filter((FILTERS.find((f) => f.key === filter) || FILTERS[0]).match);

  const writeMissing = () => act("write", async () => {
    const r = await api.createWebsiteDraftsBatch({
      lead_ids: unwritten.slice(0, 50).map((i) => i.lead_id as number), tone, instructions, sender_account_id: account === "" ? null : account,
    });
    const reasons = [...new Set(r.results.filter((x) => x.status === "skipped").map((x) => x.reason))].join(" ");
    setMessage(`${r.created} email${r.created === 1 ? "" : "s"} written${r.skipped ? `, ${r.skipped} skipped: ${reasons}` : ""}.`);
    await loadBatch(batch!.id);
  });

  const confirmSend = (ids: number[]) => act("send", async () => {
    const loaded = await Promise.all(ids.map((id) => api.draft(id)));
    setDrafts(loaded.filter((d) => d.status === "APPROVED"));
    setConfirmIds(ids);
  });

  const createCampaign = () => act("campaign", async () => {
    const r = await api.createWebsiteCampaign((campaignName || "").trim(), approved.map((i) => i.draft_id as number));
    setCampaignName(null);
    setMessage(<>{r.draft_ids.length} approved email{r.draft_ids.length === 1 ? "" : "s"} added to “{r.campaign.name}”. Nothing is sent until you start it in the <Link className="font-semibold underline" href="/campaign-queue">Campaign Queue</Link>.{r.skipped.length > 0 && ` ${r.skipped.length} skipped: ${r.skipped[0].reason}`}</>);
    await loadBatch(batch!.id);
  });

  const write = async () => {
    if (!result) return;
    setWriting(true);
    setError(null);
    setWriteMsg(null);
    try {
      const r = await api.websiteDraft(result.lead.id as number, {
        recipient_email: recipient,
        service_id: serviceId || undefined,
        tone,
        instructions,
        sender_account_id: account === "" ? null : account,
      });
      if (r.existing) setWriteMsg("An email to this company already exists, so it was opened instead of writing a second one.");
      setEditorId(r.draft.id);
      setResult({ ...result, open_draft: { id: r.draft.id, status: r.draft.status } });
      loadRecent();
    } catch (e) {
      setError(errMsg(e));
    } finally {
      setWriting(false);
    }
  };

  const override = async (decision: "relevant" | "not_relevant" | null) => {
    if (!result) return;
    setOvBusy(true);
    setError(null);
    try {
      show(await api.overrideWebsite(result.lead.id as number, decision, ovNote));
      loadRecent();
    } catch (e) {
      setError(errMsg(e));
    } finally {
      setOvBusy(false);
    }
  };

  const a = result?.analysis;
  const intelligence = result?.intelligence;
  const assessment = intelligence?.prospect_assessment;
  const overrideValue = intelligence?.manual_override;
  const effective = overrideValue?.decision === "relevant" ? "suitable" : overrideValue?.decision === "not_relevant" ? "not_suitable" : assessment?.prospect_suitability;
  const stagesComplete = intelligence?.status === "complete" && Object.values(intelligence.stages || {}).filter((s) => s.status === "succeeded").length >= 4;
  const selectedService = assessment?.selected_services?.find((s) => s.service_id === serviceId) || assessment?.selected_services?.[0];
  const websiteEmails = result?.site.contacts.emails || [];
  const services = refs.options?.services || [];

  return (
    <>
      <PageHeader
        title="Website-Based Smart Outreach"
        description="Find business websites, study each one, review the emails, then send the ones you approve."
      />
      {refs.error && (
        <div className="mb-4">
          <Alert tone="error">{refs.error}</Alert>
        </div>
      )}

      <div className="min-w-0 space-y-6">
        <WebsiteDiscovery onUse={(urls) => setBulkUrls((old) => cleanUrls([old, ...urls].join("\n")).urls.join("\n"))} />

        <Card title="2. Study businesses" description="ONEXA Intelligence reads each website, looks for real opportunities and writes a personal email for every good fit. You review every email before it is sent.">
          <div className="space-y-3">
            <Field label="Website addresses" htmlFor="w-bulk-urls" hint={`One per line, up to ${MAX_URLS}. Duplicates are removed.`}>
              <textarea id="w-bulk-urls" rows={5} className={inputCls} value={bulkUrls} onChange={(e) => setBulkUrls(e.target.value)} placeholder={"https://company-one.com\ncompany-two.com"} />
            </Field>
            <details className="text-sm">
              <summary className="cursor-pointer font-medium text-brand-900">Email options</summary>
              <div className="mt-3 grid gap-3 sm:grid-cols-3">
                <Field label="Send from" htmlFor="ws-account">
                  <select id="ws-account" className={inputCls} value={account} onChange={(e) => setAccount(e.target.value ? Number(e.target.value) : "")}>
                    <option value="">Default account</option>
                    {refs.accounts.map((x) => <option key={x.id} value={x.id} disabled={!x.is_active}>{accountLabel(x)}</option>)}
                  </select>
                </Field>
                <Field label="Tone" htmlFor="ws-tone">
                  <select id="ws-tone" className={inputCls} value={tone} onChange={(e) => setTone(e.target.value)}>
                    {TONES.map((t) => <option key={t.key} value={t.key}>{t.label}</option>)}
                  </select>
                </Field>
                <Field label="Extra instructions" htmlFor="ws-instr">
                  <input id="ws-instr" className={inputCls} value={instructions} maxLength={1000} onChange={(e) => setInstructions(e.target.value)} />
                </Field>
              </div>
            </details>
            <div className="flex flex-wrap gap-2">
              <Button className="min-w-40" onClick={study} loading={busy === "study"} disabled={!bulkUrls.trim() || running}>Study Businesses{bulkUrls.trim() ? ` (${cleanUrls(bulkUrls).urls.length})` : ""}</Button>
              <Button variant="ghost" onClick={() => setBulkUrls("")} disabled={!bulkUrls}>Clear list</Button>
            </div>
            {cleanUrls(bulkUrls).invalid.length > 0 && <p className="text-xs text-amber-700">Not a website address: {cleanUrls(bulkUrls).invalid.slice(0, 5).join(", ")}</p>}
            {batches.length > 0 && <div className="flex flex-wrap items-center gap-2">
              <label htmlFor="website-batch-select" className="text-xs text-slate-600">Previous studies</label>
              <select id="website-batch-select" className={`${inputCls} max-w-md py-2`} value={batchId || ""} onChange={(e) => { setFilter("all"); selectBatch(e.target.value || undefined); }}>
                <option value="">Choose a study</option>
                {batches.map((b) => <option key={b.id} value={b.id}>{formatDate(b.created_at)} · {b.processed}/{b.total} studied · {b.status.toLowerCase()}</option>)}
              </select>
            </div>}
          </div>
        </Card>

        {error && <Alert tone="error" onClose={() => setError(null)}>{error}</Alert>}
        {message && <Alert tone="success" onClose={() => setMessage(null)}>{message}</Alert>}

        <div ref={resultsRef} className="scroll-mt-32 empty:hidden">{batch && <Card
          title="3. Review results"
          description={`${count("QUALIFIED", "NO_EMAIL")} good fit · ${count("REVIEW")} need review · ${count("REJECTED")} not a fit · ${count("FAILED")} could not be studied · ${toReview.length} email${toReview.length === 1 ? "" : "s"} to review`}
          actions={<>
            {running && <Button variant="secondary" loading={busy === "stop"} onClick={() => act("stop", async () => setBatch(await api.cancelWebsiteBatch(batch.id)))}>Stop</Button>}
            {!running && retryable > 0 && <Button variant="secondary" loading={busy === "retry"} onClick={() => act("retry", async () => { await api.retryWebsiteBatch(batch.id); await new Promise((r) => setTimeout(r, 400)); await loadBatch(batch.id); })}>Try again ({retryable})</Button>}
            {!running && unwritten.length > 0 && <Button variant="secondary" loading={busy === "write"} onClick={writeMissing}>Write emails ({unwritten.length})</Button>}
            <Button variant="secondary" disabled={!approved.length} onClick={() => setCampaignName("")}>Create campaign ({approved.length})</Button>
            <Button variant="danger" loading={busy === "send" || sender.starting || sender.job.running} disabled={!approved.length} onClick={() => confirmSend(approved.map((i) => i.draft_id as number))}>Send approved ({approved.length})</Button>
          </>}
        >
          <div className="space-y-3">
            {running && <div className="space-y-2" role="status" aria-live="polite">
              <p className="text-xs text-slate-600">{batch.processed} of {batch.total} studied{count("STUDYING") ? ` · studying ${count("STUDYING")} now` : ""}. You can leave this page; the study continues.</p>
              <ProgressBar current={batch.processed} total={batch.total} />
            </div>}
            {sender.error && <Alert tone="error">{sender.error}</Alert>}
            {sender.result && <SendResultCard result={sender.result} />}
            <div className="flex flex-wrap gap-1.5" role="group" aria-label="Filter results">
              {FILTERS.map((f) => {
                const n = items.filter(f.match).length;
                if (!n && f.key !== "all" && f.key !== filter) return null;
                return <button key={f.key} type="button" aria-pressed={filter === f.key} onClick={() => setFilter(f.key)} className={`rounded-md px-2.5 py-1 text-xs font-medium ring-1 ring-inset ${filter === f.key ? "bg-brand-900 text-white ring-brand-900" : "bg-white text-slate-600 ring-slate-300 hover:bg-slate-50"}`}>{f.label} ({n})</button>;
              })}
            </div>
            <div className="divide-y divide-slate-100 rounded-lg border border-slate-200" data-testid="study-results">
              {visible.map((i) => {
                const queue = i.queue_status && i.draft_status !== "SENT" ? QUEUE_LABEL[i.queue_status] : "";
                return <div key={i.position} className="flex flex-wrap items-center gap-3 px-3 py-2.5 text-sm">
                  <div className="min-w-0 flex-1 basis-64">
                    <p className="font-medium text-brand-900">{i.business_name || i.url.replace(/^https?:\/\//, "").replace(/\/$/, "")}{i.industry && <span className="font-normal text-slate-500"> · {i.industry}</span>}</p>
                    <a className="break-all text-xs text-brand-700 hover:underline" href={websiteHref(i.url)} target="_blank" rel="noreferrer">{i.url}</a>
                    {i.email && <span className="text-xs text-slate-600"> · {i.email}</span>}
                    {!!i.opportunities?.length && <p className="text-xs text-slate-600">Opportunity: {i.opportunities.join("; ")}</p>}
                    {i.draft_subject && <p className="text-xs text-slate-500">Email: {i.draft_subject}</p>}
                    {i.campaign && <p className="text-xs text-slate-500">In campaign <Link className="font-medium text-brand-700 hover:underline" href="/campaign-queue">{i.campaign}</Link></p>}
                    {i.error && <p className="text-xs text-rose-700">{i.error}</p>}
                    {i.note && !i.draft_id && <p className="text-xs text-amber-700">{i.note}</p>}
                    {i.queue_error && i.queue_status !== "ACCEPTED" && <p className="text-xs text-rose-700">{i.queue_error}</p>}
                  </div>
                  <Badge value={STATUS[i.status]?.label || i.status} tone={STATUS[i.status]?.color} />
                  {i.draft_status && <StatusBadge status={i.draft_status} />}
                  {queue && <Badge value={queue} />}
                  {i.draft_id && <Button variant="secondary" className="px-2 py-1 text-xs" onClick={() => setEditorId(i.draft_id!)}>{["AWAITING_REVIEW", "DRAFT"].includes(i.draft_status || "") ? "Review email" : "Open email"}</Button>}
                  {i.lead_id && i.suitability !== undefined && <Button variant="ghost" className="px-2 py-1 text-xs" onClick={() => void openResearch(i.lead_id!)}>Research</Button>}
                </div>;
              })}
              {visible.length === 0 && <p className="px-3 py-5 text-sm text-slate-500">No results match this filter.</p>}
            </div>
          </div>
        </Card>}</div>

        <div ref={detailRef} className="scroll-mt-32 space-y-6 empty:hidden">
          {a && intelligence && result && (
            <Card
              title={`Business research: ${a.business_identity.business_name || result.lead.business_name || result.site.url}`}
              description={
                <>
                  <a href={websiteHref(result.site.final_url || result.site.url)} target="_blank" rel="noreferrer" className="text-brand-700 hover:underline">
                    {result.site.final_url || result.site.url}
                  </a>{" "}
                  · analysed {formatDate(result.analyzed_at)}
                </>
              }
            >
              <div className="space-y-4 text-sm">
                <div className="rounded-lg border border-slate-200 p-3">
                  <p className="font-semibold text-brand-900">Business profile</p>
                  <p className="mt-1">{a.business_understanding.description || "No business description was verified."}</p>
                  <dl className="mt-3 grid gap-2 sm:grid-cols-2">
                    <div><dt className="text-xs text-slate-500">Industry / model</dt><dd>{[a.business_identity.industry, a.business_identity.business_model].filter(Boolean).join(" · ") || "Unknown"}</dd></div>
                    <div><dt className="text-xs text-slate-500">Location / service area</dt><dd>{[a.business_identity.location, ...(a.business_understanding.service_area || [])].filter(Boolean).join(" · ") || "Unknown"}</dd></div>
                    <div><dt className="text-xs text-slate-500">Services</dt><dd>{a.business_understanding.main_services.join(", ") || "Unknown"}</dd></div>
                    <div><dt className="text-xs text-slate-500">Target customers</dt><dd>{a.business_understanding.target_customers.join(", ") || "Unknown"}</dd></div>
                    <div><dt className="text-xs text-slate-500">Website status</dt><dd>{a.business_identity.website_status}</dd></div>
                    <div><dt className="text-xs text-slate-500">Confidence</dt><dd>{a.research_quality.confidence} · {a.research_quality.research_complete ? "research complete" : "research incomplete"}</dd></div>
                  </dl>
                </div>

                {!stagesComplete && (
                  <div className="space-y-3 rounded-lg bg-slate-50 p-3">
                    <p className="font-medium text-amber-800">Analysis is incomplete. Email drafting stays blocked until all stages succeed.</p>
                    {intelligence.error && <p className="text-xs text-slate-600">{intelligence.error}</p>}
                    {Object.entries(intelligence.stages || {}).map(([stage, detail]) => <p key={stage} className="text-xs text-slate-600">{stage.replaceAll("_", " ")}: {detail.status}{detail.error ? ` — ${detail.error}` : ""} (attempts: {detail.attempts || 0})</p>)}
                    <p className="text-xs text-slate-500">Add any relevant context below, then retry the research stages.</p>
                    <Field label="What you know about this company" htmlFor="w-notes">
                      <textarea id="w-notes" rows={3} className={inputCls} value={notes} maxLength={2000} onChange={(e) => setNotes(e.target.value)} placeholder="e.g. They build custom homes in Dayton and do their own permit drawings." />
                    </Field>
                    <div className="flex flex-wrap gap-2">
                      <Button variant="secondary" onClick={() => analyze(true)} loading={analyzing} disabled={!notes.trim()}>
                        Analyze again with my notes
                      </Button>
                      <Button variant="ghost" onClick={() => analyze(false)} loading={analyzing}>
                        Retry website
                      </Button>
                    </div>
                  </div>
                )}

                {(a.digital_presence.website_features.length > 0 || a.digital_presence.customer_interaction_features.length > 0 || a.digital_presence.observed_limitations.length > 0) && <p><strong>Digital presence:</strong> {[...a.digital_presence.website_features, ...a.digital_presence.customer_interaction_features, ...a.digital_presence.observed_limitations].join(" · ")}</p>}
                <div className="grid gap-2 sm:grid-cols-3">
                  <p><strong>Observable processes:</strong> {a.technology_research.observable_processes.join(" · ") || "Unknown"}</p>
                  <p><strong>Potential technology opportunities:</strong> {a.technology_research.potential_technology_opportunities.join(" · ") || "Unknown"}</p>
                  <p><strong>Unknown information:</strong> {[...a.technology_research.unknown_information, ...a.research_quality.missing_information].join(" · ") || "None reported"}</p>
                </div>
                {a.evidence.length > 0 && (
                  <div>
                    <p className="text-xs font-semibold uppercase tracking-wide text-slate-500">Research evidence</p>
                    <ul className="mt-1 space-y-1.5">
                      {a.evidence.map((e, i) => (
                        <li key={i} className="border-l-2 border-brand-200 pl-3">
                          <span>{e.finding}</span>{" "}
                          <span className="text-xs text-slate-400">{e.evidence_type} · {e.source}</span>
                        </li>
                      ))}
                    </ul>
                  </div>
                )}

                {(result.site.contacts.emails.length > 0 || result.site.contacts.phones.length > 0) && (
                  <p className="text-xs text-slate-600">
                    Public contacts found: {[...result.site.contacts.emails, ...result.site.contacts.phones].join(" · ")}
                  </p>
                )}
                <div className="grid gap-3 md:grid-cols-2">
                  {(["website_digital", "automation"] as const).map((kind) => {
                    const part = intelligence.opportunities?.[kind];
                    return <section key={kind} className="rounded-lg border border-slate-200 p-3"><h3 className="font-semibold text-brand-900">{kind === "website_digital" ? "Website / digital opportunities" : "Automation opportunities"}</h3><p className="text-xs text-slate-500">Status: {part?.assessment_status || "incomplete"}</p><ul className="mt-2 list-disc space-y-2 pl-4">{(part?.opportunities || []).map((op, i) => <li key={i}><strong>{op.opportunity}</strong>{op.basis && <span>: {op.basis}</span>}<ul className="list-disc pl-4 text-xs text-slate-500">{op.evidence.map((item, j) => <li key={j}>{item.finding} ({item.evidence_type})</li>)}</ul></li>)}</ul>{!part?.opportunities?.length && <p className="mt-1 text-slate-500">No supported opportunities returned.</p>}</section>;
                  })}
                </div>
                <section className="rounded-lg border border-slate-200 p-3">
                  <h3 className="font-semibold text-brand-900">Assessment</h3>
                  {assessment ? <><Alert tone={effective ? DECISION_TEXT[effective].tone : "warning"} title={`Suitability: ${effective ? DECISION_TEXT[effective].title : "Pending"}`}><p>{assessment.rationale}</p><p className="mt-1 text-xs">Score: {assessment.suitability_score}/100</p>{overrideValue && <p className="mt-1 font-medium">Manual override saved; AI assessment remains {assessment.prospect_suitability}.</p>}</Alert><p className="mt-2"><strong>Selected services:</strong> {assessment.selected_services.map((s) => `${s.service_id}: ${s.reason}`).join(" · ") || "None selected"}</p><p className="mt-1"><strong>Unknowns:</strong> {assessment.unknowns.join(" · ") || "None reported"}</p></> : <p>Waiting for both Prompt 2 assessments to succeed.</p>}
                </section>

                <details className="text-xs text-slate-500">
                  <summary className="cursor-pointer">Pages read ({result.site.pages.length})</summary>
                  <ul className="mt-1 list-disc pl-4">
                    {result.site.pages.map((p) => (
                      <li key={p.url} className="break-all">
                        {p.url} {p.title && `— ${p.title}`}
                      </li>
                    ))}
                    {result.site.failed_pages.map((p) => (
                      <li key={p.url} className="break-all text-slate-400">
                        {p.url} — not available ({p.error})
                      </li>
                    ))}
                  </ul>
                </details>
              </div>
            </Card>
          )}

          {a && intelligence && (
            <Card title="Your decision" description="Your decision is saved separately and takes priority for outreach without changing the AI assessment.">
              {overrideValue ? (
                <div className="space-y-3 text-sm">
                  <p>
                    You marked this company as <DecisionBadge decision={overrideValue.decision} /> on {formatDate(overrideValue.at)}: “{overrideValue.note}”. The AI assessed it as{" "}
                    <strong>{assessment?.prospect_suitability || "pending"}</strong>.
                  </p>
                  <Button variant="secondary" onClick={() => override(null)} loading={ovBusy}>
                    Remove my decision (use the AI’s)
                  </Button>
                </div>
              ) : (
                <div className="space-y-3">
                  <Field label="Mark this company as" htmlFor="ov-dec">
                    <select id="ov-dec" className={inputCls} value={ovDecision} onChange={(e) => setOvDecision(e.target.value as "relevant" | "not_relevant")}>
                      <option value="relevant">Relevant — I want to contact them</option>
                      <option value="not_relevant">Not relevant — don’t contact them</option>
                    </select>
                  </Field>
                  <Field label="Reason (required)" htmlFor="ov-note">
                    <input id="ov-note" className={inputCls} value={ovNote} maxLength={500} placeholder="e.g. They told us they are planning an extension" onChange={(e) => setOvNote(e.target.value)} />
                  </Field>
                  <Button variant="secondary" onClick={() => override(ovDecision)} loading={ovBusy} disabled={ovNote.trim().length < 3}>
                    Save my decision
                  </Button>
                </div>
              )}
            </Card>
          )}
          {a && intelligence && stagesComplete && effective === "suitable" && (
            <Card title="Write the email" description="Uses only facts verified on the website. Review the draft before anything is sent.">
              <div className="space-y-4">
                {result?.open_draft && (
                  <Alert tone="info">
                    This company already has an email ({<StatusBadge status={result.open_draft.status} />}).{" "}
                    <button className="font-semibold underline" onClick={() => setEditorId(result.open_draft!.id)}>
                      Open it
                    </button>
                  </Alert>
                )}
                <Field label="Send to" htmlFor="w-to" hint={websiteEmails.length ? "Addresses found on the website are suggested." : "No email address was found on the website; type one."}>
                  <input id="w-to" list="w-emails" className={inputCls} value={recipient} onChange={(e) => setRecipient(e.target.value)} placeholder="name@company.com" />
                  <datalist id="w-emails">
                    {websiteEmails.map((e) => (
                      <option key={e} value={e} />
                    ))}
                  </datalist>
                </Field>
                <Field label="Service to offer" htmlFor="w-service" hint={selectedService ? `Recommended: ${selectedService.reason}` : "Choose a service manually."}>
                  <select id="w-service" className={inputCls} value={serviceId} onChange={(e) => setServiceId(e.target.value)}>
                    <option value="">— choose a service —</option>
                    {services.map((s) => (
                      <option key={s.id} value={s.id}>
                        {s.id}. {s.category}
                        {assessment?.selected_services?.some((selected) => selected.service_id === s.id) ? " (recommended)" : ""}
                      </option>
                    ))}
                  </select>
                </Field>
                <div className="grid gap-4 sm:grid-cols-2">
                  <Field label="Tone" htmlFor="w-tone">
                    <select id="w-tone" className={inputCls} value={tone} onChange={(e) => setTone(e.target.value)}>
                      {TONES.map((t) => (
                        <option key={t.key} value={t.key}>
                          {t.label}
                        </option>
                      ))}
                    </select>
                  </Field>
                  <Field label="Send from" htmlFor="w-account">
                    <select id="w-account" className={inputCls} value={account} onChange={(e) => setAccount(e.target.value ? Number(e.target.value) : "")}>
                      <option value="">Default account</option>
                      {refs.accounts.map((x) => (
                        <option key={x.id} value={x.id} disabled={!x.is_active}>
                          {accountLabel(x)}
                        </option>
                      ))}
                    </select>
                  </Field>
                </div>
                <Field label="Extra instructions (optional)" htmlFor="w-instr" hint='e.g. "Mention we can start with one small project".'>
                  <input id="w-instr" className={inputCls} value={instructions} maxLength={1000} onChange={(e) => setInstructions(e.target.value)} />
                </Field>
            <Button className="w-full" onClick={write} loading={writing} disabled={!recipient.trim()}>
                  ✎ Write email
                </Button>
                {writeMsg && <Alert tone="info">{writeMsg}</Alert>}
              </div>
            </Card>
          )}

        </div>

          <details className="rounded-xl border border-slate-200 bg-white p-4 shadow-card">
            <summary className="cursor-pointer font-semibold text-brand-900">Recent business analyses ({recent.length})</summary>
            <div className="mt-3">
            <DataTable<WebsiteRecent>
              testId="website-recent"
              rows={recent}
              rowKey={(r) => r.lead_id}
              loading={recentLoading}
              onRowClick={(r) =>
                api
                  .websiteLead(r.lead_id)
                  .then((x) => {
                    setUrl(x.site.url);
                    show(x);
                  })
                  .catch((e) => setError(errMsg(e)))
              }
              emptyMessage="No websites analysed yet."
              columns={[
                {
                  key: "business_name",
                  header: "Company",
                  render: (r) => (
                    <div className="min-w-0">
                      <p className="font-medium text-slate-900">{r.business_name || "—"}</p>
                      <p className="break-all text-xs text-slate-500">{r.website.replace(/^https?:\/\//, "").replace(/\/$/, "")}</p>
                    </div>
                  ),
                },
                {
                  key: "effective_decision",
                  header: "Decision",
                  render: (r) => (
                    <span className="flex flex-wrap items-center gap-1">
                      <Badge value={r.stage_status !== "complete" ? "incomplete · review" : r.effective_decision.replaceAll("_", " ")} />
                      {r.overridden && <span className="text-xs text-slate-500">(your decision)</span>}
                    </span>
                  ),
                },
                { key: "recommended_service", header: "Recommended service" },
                {
                  key: "open_draft",
                  header: "Email",
                  value: (r) => (r.email_sent ? "sent" : r.open_draft?.status || ""),
                  render: (r) =>
                    r.email_sent ? (
                      <Badge value="Sent" />
                    ) : r.open_draft ? (
                      <button
                        className="underline"
                        onClick={(e) => {
                          e.stopPropagation();
                          setEditorId(r.open_draft!.id);
                        }}
                      >
                        <StatusBadge status={r.open_draft.status} />
                      </button>
                    ) : (
                      <span className="text-slate-400">—</span>
                    ),
                },
                { key: "analyzed_at", header: "Analysed", render: (r) => formatDate(r.analyzed_at) },
              ]}
            />
            </div>
          </details>
      </div>

      <Modal
        open={campaignName !== null}
        title="Create campaign"
        onClose={() => setCampaignName(null)}
        footer={<><Button variant="secondary" onClick={() => setCampaignName(null)}>Close</Button><Button loading={busy === "campaign"} disabled={!campaignName?.trim()} onClick={createCampaign}>Create campaign</Button></>}
      >
        <Field label="Campaign name" htmlFor="ws-campaign" hint={`Holds the ${approved.length} approved email${approved.length === 1 ? "" : "s"} of this study. You start sending from the Campaign Queue.`}>
          <input id="ws-campaign" className={inputCls} value={campaignName || ""} maxLength={120} onChange={(e) => setCampaignName(e.target.value)} placeholder="Dental clinics, Lahore" />
        </Field>
        {error && <div className="mt-3"><Alert tone="error">{error}</Alert></div>}
      </Modal>
      <SendConfirmModal
        drafts={confirmIds ? drafts : null}
        accounts={refs.accounts}
        dryRun={sender.dryRun}
        onCancel={() => setConfirmIds(null)}
        onRemove={(id) => setDrafts((list) => list.filter((d) => d.id !== id))}
        onConfirm={(ids) => { setConfirmIds(null); void sender.start(ids); }}
      />
      <DraftEditor
        draftId={editorId}
        onClose={() => setEditorId(null)}
        onChanged={() => { void loadRecent(); if (batchId) loadBatch(batchId).catch(() => undefined); }}
        onSendNow={(draft) => { setEditorId(null); void confirmSend([draft.id]); }}
        accounts={refs.accounts}
        proposals={refs.proposals}
        recipientTypes={[]}
        showSendNow
      />
    </>
  );
}
