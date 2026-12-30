"use client";

import { useEffect, useState } from "react";
import { Alert, Badge, Button, Card, Field, inputCls, ProgressBar } from "@/components/ui";
import { api, ApiError } from "@/lib/api";
import { useJob } from "@/lib/app-state";
import { websiteHref } from "@/lib/format";
import type { DiscoveryProvider, WebsiteDiscoveryResult } from "@/lib/types";

const JOB_KEY = "onexa.websiteDiscoveryJob";

/** Step 1 of Website Outreach: keyword + location -> business websites. */
export function WebsiteDiscovery({ onUse }: { onUse: (urls: string[]) => void }) {
  const [providers, setProviders] = useState<DiscoveryProvider[] | null>(null);
  const [keyword, setKeyword] = useState("");
  const [location, setLocation] = useState("");
  const [limit, setLimit] = useState(20);
  const [provider, setProvider] = useState("auto");
  const [jobId, setJobId] = useState<string>();
  const [starting, setStarting] = useState(false);
  const [result, setResult] = useState<WebsiteDiscoveryResult | null>(null);
  const [selected, setSelected] = useState<Set<string>>(new Set());
  const [message, setMessage] = useState("");
  const [error, setError] = useState<string | null>(null);

  const remember = (id?: string) => {
    setJobId(id);
    try {
      if (id) window.sessionStorage.setItem(JOB_KEY, id);
      else window.sessionStorage.removeItem(JOB_KEY);
    } catch { /* private browsing: results just aren't remembered */ }
  };

  useEffect(() => {
    api.discoveryProviders().then((r) => setProviders(r.providers)).catch(() => setProviders([]));
    try { setJobId(window.sessionStorage.getItem(JOB_KEY) || undefined); } catch { /* as above */ }
  }, []);

  const job = useJob<WebsiteDiscoveryResult>(jobId, (j) => {
    if (j.status === "failed") setError(j.error || "The website search failed.");
    if (j.result) {
      setResult(j.result);
      setKeyword((v) => v || j.result!.keyword);
      setLocation((v) => v || j.result!.location);
      setSelected(new Set(j.result.results.filter((r) => !r.already_emailed).map((r) => r.url)));
    }
  }, () => remember(undefined));

  const search = async () => {
    setStarting(true); setError(null); setMessage(""); setResult(null);
    try {
      remember((await api.discoverWebsites({ keyword, location, limit, provider })).id);
    } catch (e) {
      setError(e instanceof ApiError ? e.message : String(e));
    } finally { setStarting(false); }
  };

  const chosen = (result?.results || []).filter((r) => selected.has(r.url)).map((r) => r.url);
  const copy = async () => {
    try {
      await navigator.clipboard.writeText(chosen.join("\n"));
      setMessage(`${chosen.length} address${chosen.length === 1 ? "" : "es"} copied.`);
    } catch { setMessage("The browser blocked copying. Use “Add to outreach list” instead."); }
  };
  const toggle = (url: string) => setSelected((old) => {
    const next = new Set(old);
    if (!next.delete(url)) next.add(url);
    return next;
  });

  const configured = (providers || []).filter((p) => p.configured);
  const busy = starting || job.running;
  const progress = job.job?.progress;

  return (
    <Card title="1. Find websites" description="Search Google for businesses by keyword and location, then choose which websites to study.">
      <div className="space-y-3">
        {providers && configured.length === 0 && (
          <Alert tone="warning" title="Website search is not set up yet">
            Add {providers.map((p) => p.setting).join(" or ") || "a search API key"} to the backend .env file and restart the backend. You can still paste websites in step 2.
          </Alert>
        )}
        <form className="space-y-3" onSubmit={(e) => { e.preventDefault(); void search(); }}>
          <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-4">
            <Field label="Keyword" htmlFor="wd-keyword"><input id="wd-keyword" className={inputCls} value={keyword} maxLength={120} placeholder="Dental Clinics" onChange={(e) => setKeyword(e.target.value)} /></Field>
            <Field label="Location" htmlFor="wd-location"><input id="wd-location" className={inputCls} value={location} maxLength={160} placeholder="Lahore, Pakistan" onChange={(e) => setLocation(e.target.value)} /></Field>
            <Field label="Number of websites" htmlFor="wd-limit"><input id="wd-limit" type="number" min={1} max={100} className={inputCls} value={limit} onChange={(e) => setLimit(Math.max(1, Math.min(100, Number(e.target.value) || 1)))} /></Field>
            <Field label="Search with" htmlFor="wd-provider">
              <select id="wd-provider" className={inputCls} value={provider} onChange={(e) => setProvider(e.target.value)}>
                <option value="auto">All available sources</option>
                {(providers || []).map((p) => <option key={p.key} value={p.key} disabled={!p.configured}>{p.name}{p.configured ? "" : " (not set up)"}</option>)}
              </select>
            </Field>
          </div>
          <Button type="submit" loading={busy} disabled={keyword.trim().length < 2 || configured.length === 0}>Find Websites</Button>
        </form>
        {job.running && progress && <div className="space-y-2" role="status" aria-live="polite">
          <p className="text-xs text-slate-600">{progress.message || "Searching…"}</p>
          <ProgressBar current={progress.current} total={progress.total} />
        </div>}
        {error && <Alert tone="error" onClose={() => setError(null)}>{error}</Alert>}

        {result && <div className="space-y-3">
          {result.warnings.map((w) => <Alert key={w} tone="warning" title="The search stopped early">{w}</Alert>)}
          <p className="text-sm text-slate-600">
            {result.results.length} website{result.results.length === 1 ? "" : "s"} found for “{result.keyword}{result.location ? `, ${result.location}` : ""}” from {result.listed} listings.
            {result.results.length < result.requested && result.warnings.length === 0 && " There are no more matching results."}
          </p>
          {result.results.length > 0 && <>
            <div className="max-h-96 divide-y divide-slate-100 overflow-y-auto rounded-lg border border-slate-200" data-testid="discovery-results">
              {result.results.map((r) => <label key={r.url} className="flex cursor-pointer items-start gap-3 px-3 py-2.5 text-sm hover:bg-slate-50">
                <input type="checkbox" className="mt-1" checked={selected.has(r.url)} onChange={() => toggle(r.url)} aria-label={`Select ${r.name || r.url}`} />
                <span className="min-w-0 flex-1">
                  <span className="block font-medium text-brand-900">{r.name || r.url}</span>
                  <a className="break-all text-xs text-brand-700 hover:underline" href={websiteHref(r.url)} target="_blank" rel="noreferrer">{r.url}</a>
                  <span className="block text-xs text-slate-500">{[r.description, r.address, r.phone].filter(Boolean).join(" · ")}</span>
                </span>
                {r.already_emailed ? <Badge value="Already emailed" /> : r.lead_id ? <Badge value="Known company" /> : null}
                <span className="text-xs tabular-nums text-slate-500" title="How clearly the listing matches your keyword and location">{r.score}%</span>
              </label>)}
            </div>
            <div className="flex flex-wrap items-center gap-2">
              <Button onClick={() => { onUse(chosen); setMessage(`${chosen.length} website${chosen.length === 1 ? "" : "s"} added to the outreach list below.`); }} disabled={!chosen.length}>Add to outreach list ({chosen.length})</Button>
              <Button variant="secondary" onClick={() => void copy()} disabled={!chosen.length}>Copy addresses</Button>
              <Button variant="ghost" onClick={() => setSelected(chosen.length === result.results.length ? new Set() : new Set(result.results.map((r) => r.url)))}>{chosen.length === result.results.length ? "Select none" : "Select all"}</Button>
            </div>
          </>}
          {message && <p role="status" className="text-sm text-emerald-700">{message}</p>}
          {result.excluded.length + result.unreachable.length > 0 && <details className="text-xs text-slate-500">
            <summary className="cursor-pointer">Left out ({result.excluded.length + result.unreachable.length})</summary>
            <ul className="mt-1 max-h-48 list-disc overflow-y-auto pl-4">
              {[...result.unreachable, ...result.excluded].map((r, i) => <li key={i} className="break-all">{r.name || r.url || "Listing"}: {r.reason}</li>)}
            </ul>
          </details>}
        </div>}
      </div>
    </Card>
  );
}
